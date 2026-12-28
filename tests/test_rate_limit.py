"""Tests for HTTP 429 (rate limit) handling in setup and coordinators.

Ported from upstream #558 (coordinators and setup) and #582 (repeated
setup back-off), adapted to the fork: the fork's coordinator keeps its own
retry loop for HTTP 5xx/timeouts and its pending-write verification, so the
429 path is tested through the fork's ``_async_update_with_retry`` wrapper
instead of upstream's ``_async_update_data``.

The remembered escalating back-off (upstream #615) is covered here too:
unknown/short durations escalate 300 -> 600 -> 1200 -> 2400 -> 3600 s,
a longer server duration is honoured, polls and writes are gated locally
while a block is remembered, the state is shared per account, and only a
successful main poll resets the streak.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ariston.ariston_api import ConnectionException
from ariston.base_device import AristonBaseDevice
from ariston.const import DeviceAttribute, SystemType
from homeassistant.const import CONF_DEVICE, CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.ariston import COORDINATOR, async_setup_entry
from custom_components.ariston.const import BUS_ERRORS_COORDINATOR
from custom_components.ariston.coordinator import DeviceDataUpdateCoordinator
from custom_components.ariston.rate_limit import (
    RATE_LIMIT_STATE_KEY,
    RateLimitState,
    get_rate_limit_state,
    pad_block_delay,
    rate_limit_retry_after,
)

OWNER = ("user@example.com", "https://www.ariston-net.remotethermo.com/api/v2/")


@pytest.fixture(autouse=True)
def no_jitter(monkeypatch):
    """Pin the upward jitter to zero so delays assert exactly."""
    monkeypatch.setattr(
        "custom_components.ariston.rate_limit._jitter_seconds", lambda delay: 0
    )


# --- Helpers --------------------------------------------------------------


def test_pad_block_delay_rounds_up_and_adds_margin():
    assert pad_block_delay(900) == 902
    assert pad_block_delay(60.1) == 63


def test_rate_limit_retry_after_classifies_errors():
    """A 429 with a duration, a legacy 429, and non-429 errors."""
    assert rate_limit_retry_after(ConnectionException(429, retry_after=120)) == 120
    # Older library shape: 429 without a duration.
    assert rate_limit_retry_after(ConnectionException(429, b"blocked")) == 0
    assert rate_limit_retry_after(ConnectionException(500)) is None
    assert rate_limit_retry_after(RuntimeError("boom")) is None


def test_rate_limit_retry_after_finds_wrapped_login_429():
    """A 429 raised during login is wrapped in an empty exception."""
    wrapped = ConnectionException()
    wrapped.__cause__ = ConnectionException(429, retry_after=120)
    assert rate_limit_retry_after(wrapped) == 120


def test_rate_limit_retry_after_uses_client_block_deadline():
    """Without retry_after, the client's _blocked_until is the delay."""
    api = SimpleNamespace(_blocked_until=time.time() + 300)
    assert rate_limit_retry_after(ConnectionException(429), api) == pytest.approx(
        300, abs=2
    )


# --- Remembered back-off state --------------------------------------------


def test_unknown_duration_escalates_to_hourly_cap():
    """Upstream #615: unparsable 429s must not probe every poll forever."""
    state = RateLimitState()
    now = 1000.0
    delays = []
    for _ in range(7):
        delays.append(state.register(0, now=now))
        now += delays[-1] + 1  # probe again only after the block expires
    assert delays == [300, 600, 1200, 2400, 3600, 3600, 3600]
    assert state.streak == 7


def test_short_server_duration_is_a_floor_not_the_wait():
    """A block that keeps answering "60 seconds" still backs off."""
    state = RateLimitState()
    assert state.register(60, now=0) == 300
    assert state.register(60, now=301) == 600
    assert state.register(60, now=902) == 1200


def test_long_server_duration_is_honoured_above_the_cap():
    """Retry-After is never violated, even beyond the 3600 s cap."""
    state = RateLimitState()
    assert state.register(7200, now=0) == 7200
    assert state.remaining(now=3600) == 3600


def test_register_while_blocked_does_not_advance_streak():
    """Concurrent coordinators/writes share one episode, not one each."""
    state = RateLimitState()
    assert state.register(0, now=0) == 300
    assert state.register(0, now=10) == 290
    assert state.register(60, now=10) == 290
    assert state.streak == 1
    # A longer server duration extends the remembered deadline.
    assert state.register(900, now=10) == 900
    assert state.remaining(now=10) == 900
    assert state.streak == 1


def test_record_success_resets_streak_and_block():
    state = RateLimitState()
    state.register(0, now=0)
    state.register(0, now=301)
    assert state.record_success() is True
    assert state.streak == 0
    assert state.remaining(now=301) == 0
    assert state.record_success() is False
    # The next block starts from the base again.
    assert state.register(0, now=400) == 300


def test_jitter_only_ever_lengthens_the_wait(monkeypatch):
    """Real jitter: never below the server duration or the escalation."""
    monkeypatch.undo()  # drop the autouse no-jitter pin for this test
    for _ in range(50):
        state = RateLimitState()
        delay = state.register(60, now=0)
        assert 300 <= delay <= 315  # 5% of 300, capped at 30 s
        state = RateLimitState()
        assert 7200 <= state.register(7200, now=0) <= 7230


def test_state_is_shared_per_account_and_endpoint():
    """Entries for one account share; another account/endpoint does not."""
    hass = MagicMock()
    hass.data = {}
    first = get_rate_limit_state(hass, OWNER)
    assert get_rate_limit_state(hass, OWNER) is first
    assert get_rate_limit_state(hass, ("other@example.com", OWNER[1])) is not first
    assert (
        get_rate_limit_state(hass, (OWNER[0], "https://example.invalid/")) is not first
    )
    assert set(hass.data[RATE_LIMIT_STATE_KEY]) == {
        OWNER,
        ("other@example.com", OWNER[1]),
        (OWNER[0], "https://example.invalid/"),
    }


# --- Coordinator ----------------------------------------------------------


@pytest.fixture
async def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock()
    hass.loop = asyncio.get_running_loop()
    return hass


@pytest.fixture
def mock_device():
    """Create a mock Ariston device."""
    device = MagicMock(spec=AristonBaseDevice)
    device.name = "Test Device"
    device.gateway = "test-gateway"
    return device


def _coordinator(mock_hass, mock_device, error, interval=300):
    coordinator = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=MagicMock(),
        device=mock_device,
        scan_interval_seconds=interval,
        coordinator_name="test",
        async_update_state=AsyncMock(side_effect=error),
    )
    return coordinator


async def test_long_block_delays_next_poll(mock_hass, mock_device):
    """A block longer than the interval is reported with a padded delay."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, retry_after=900)
    )

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.retry_after == 902


async def test_short_block_still_backs_off_to_the_base(mock_hass, mock_device):
    """A 60 s server duration waits the 300 s base, not the next poll.

    Before the remembered back-off this kept the normal schedule, so a
    persistent short block was probed (and logged) every poll forever.
    """
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, retry_after=60)
    )

    await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.retry_after == 302
    assert coordinator.rate_limit.streak == 1


async def test_legacy_429_is_reported_as_update_failed(mock_hass, mock_device, caplog):
    """A legacy 429 fails the poll with one concise line, no traceback."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, b"Requests are blocked")
    )

    with caplog.at_level(logging.ERROR):
        await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    # Unknown duration: the remembered base back-off applies.
    assert coordinator.last_exception.retry_after == 302
    assert "Unexpected error" not in caplog.text
    assert "rate limiting" in caplog.text


async def test_first_refresh_passes_short_delay_through(mock_hass, mock_device):
    """On the first refresh, even a short block delay is passed on."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, retry_after=60)
    )
    coordinator._in_first_refresh = True

    await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.retry_after == 302


async def test_rate_limit_does_not_retry_inside_poll(mock_hass, mock_device):
    """The library already retried once; the coordinator must not retry again."""
    call_count = 0

    async def failing_update():
        nonlocal call_count
        call_count += 1
        raise ConnectionException(429, retry_after=900)

    coordinator = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=MagicMock(),
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name="test",
        async_update_state=failing_update,
    )

    await coordinator.async_refresh()

    assert call_count == 1
    assert isinstance(coordinator.last_exception, UpdateFailed)


async def test_persistent_429_escalates_across_polls(mock_hass, mock_device):
    """Each probe after expiry that still gets 429 waits twice as long."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, b"blocked")
    )
    for expected in (302, 602, 1202, 2402, 3602, 3602):
        await coordinator.async_refresh()
        assert coordinator.last_exception.retry_after == expected
        # Simulate the block expiring before the next scheduled probe.
        coordinator.rate_limit.blocked_until = 0
    assert coordinator.rate_limit.streak == 6


async def test_poll_during_block_is_gated_without_network_or_warning(
    mock_hass, mock_device, caplog
):
    """Manual refreshes during a block: no request, no warning spam."""
    calls = 0

    async def failing_update():
        nonlocal calls
        calls += 1
        raise ConnectionException(429, retry_after=60)

    coordinator = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=MagicMock(),
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name=COORDINATOR,
        async_update_state=failing_update,
    )
    with caplog.at_level(logging.WARNING):
        await coordinator.async_refresh()
        # One warning from the integration plus Home Assistant's own
        # one-time "error fetching" line for the success->failure edge.
        records_after_first = len(caplog.records)
        for _ in range(10):
            await coordinator.async_refresh()

    assert calls == 1
    assert coordinator.rate_limit.streak == 1
    assert coordinator.last_update_success is False  # entities unavailable
    # Gated refreshes add no log lines at all.
    assert len(caplog.records) == records_after_first
    assert records_after_first <= 2
    assert 0 < coordinator.last_exception.retry_after <= 302


async def test_coordinators_for_same_account_share_the_gate(mock_hass, mock_device):
    """One coordinator's 429 gates the others; another account is free."""
    mock_hass.data = {}
    entry = MagicMock()
    entry.data = {CONF_USERNAME: OWNER[0]}
    main = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=entry,
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name=COORDINATOR,
        async_update_state=AsyncMock(
            side_effect=ConnectionException(429, retry_after=60)
        ),
    )
    bus_update = AsyncMock()
    bus = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=entry,
        device=mock_device,
        scan_interval_seconds=900,
        coordinator_name=BUS_ERRORS_COORDINATOR,
        async_update_state=bus_update,
    )
    other_entry = MagicMock()
    other_entry.data = {CONF_USERNAME: "other@example.com"}
    other_update = AsyncMock()
    other = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=other_entry,
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name=COORDINATOR,
        async_update_state=other_update,
    )

    await main.async_refresh()
    await bus.async_refresh()
    await other.async_refresh()

    assert bus.rate_limit is main.rate_limit
    bus_update.assert_not_awaited()
    assert bus.last_update_success is False
    other_update.assert_awaited_once()
    assert other.last_update_success is True


async def test_only_main_poll_success_resets_the_streak(mock_hass, mock_device):
    """Bus-errors success must not reset; main success must (#615)."""
    mock_hass.data = {}
    entry = MagicMock()
    entry.data = {CONF_USERNAME: OWNER[0]}
    main_update = AsyncMock(side_effect=ConnectionException(429, retry_after=60))
    main = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=entry,
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name=COORDINATOR,
        async_update_state=main_update,
    )
    bus = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=entry,
        device=mock_device,
        scan_interval_seconds=900,
        coordinator_name=BUS_ERRORS_COORDINATOR,
        async_update_state=AsyncMock(),
    )

    await main.async_refresh()
    assert main.rate_limit.streak == 1
    main.rate_limit.blocked_until = 0  # block expires
    await bus.async_refresh()
    assert bus.last_update_success is True
    assert main.rate_limit.streak == 1  # not reset by the secondary poll

    main_update.side_effect = None
    await main.async_refresh()
    assert main.last_update_success is True
    assert main.rate_limit.streak == 0


async def test_write_during_block_is_refused_honestly(mock_hass, mock_device):
    """Commands are not sent, not queued, and pending writes survive."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, retry_after=60)
    )
    coordinator.coordinator_name = COORDINATOR
    await coordinator.async_refresh()

    write = AsyncMock()
    with pytest.raises(HomeAssistantError, match="was not sent"):
        await coordinator.async_apply_write("temperature", 55, write)
    write.assert_not_awaited()
    assert coordinator.pending_writes == {}


async def test_write_429_is_remembered_and_reported(mock_hass, mock_device):
    """A command hitting 429 starts the back-off with a clean error."""
    coordinator = DeviceDataUpdateCoordinator(
        hass=mock_hass,
        entry=MagicMock(),
        device=mock_device,
        scan_interval_seconds=300,
        coordinator_name=COORDINATOR,
        async_update_state=AsyncMock(),
    )
    write = AsyncMock(side_effect=ConnectionException(429, retry_after=60))

    with pytest.raises(HomeAssistantError, match="rate limiting"):
        await coordinator.async_guarded_write(write)

    assert coordinator.rate_limit.streak == 1
    assert coordinator.rate_limit.remaining() > 0
    # And the next command is refused locally without another request.
    write.reset_mock()
    with pytest.raises(HomeAssistantError, match="was not sent"):
        await coordinator.async_guarded_write(write)
    write.assert_not_awaited()


# --- Setup ----------------------------------------------------------------


@pytest.fixture
def hass():
    """Create a minimal Home Assistant instance with a real data dict."""
    hass = MagicMock()
    hass.data = {}
    hass.config.units = METRIC_SYSTEM
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    return hass


@pytest.fixture
def entry():
    """Create a config entry for a device without metering."""
    entry = MagicMock()
    entry.entry_id = "entry-id"
    entry.data = {
        CONF_USERNAME: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_DEVICE: {
            DeviceAttribute.NAME: "Boiler",
            DeviceAttribute.GW: "gateway",
        },
    }
    entry.options = {}
    entry.runtime_data = None
    entry.add_update_listener = MagicMock(return_value=MagicMock())
    return entry


@pytest.fixture
def device():
    """Create a VELIS device without metering."""
    device = MagicMock()
    device.name = "Boiler"
    device.system_type = SystemType.VELIS
    device.has_metering = False
    device.features = {"feature": True}
    device.async_get_features = AsyncMock()
    device.async_update_state = AsyncMock()
    device.async_get_bus_errors = AsyncMock()
    device.async_update_energy = AsyncMock()
    return device


def _coordinator_factory():
    def _make_coordinator(*args, **kwargs):
        coordinator = MagicMock()
        coordinator.async_config_entry_first_refresh = AsyncMock()
        coordinator.async_refresh = AsyncMock()
        return coordinator

    return _make_coordinator


async def test_setup_rate_limit_raises_not_ready_with_delay(hass, entry):
    """A 429 on connect waits out the base back-off, not the short duration."""
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(
        side_effect=ConnectionException(429, retry_after=120)
    )

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    # max(120 server, 300 base) padded for timer rounding.
    assert excinfo.value.retry_after == 302
    state = get_rate_limit_state(hass, OWNER)
    assert state.streak == 1
    assert state.last_delay == 300
    ariston.async_connect.assert_awaited_once()


async def test_setup_does_not_contact_ariston_while_blocked(hass, entry):
    """A remembered block is honoured before any Ariston call is made.

    This is also the reload/options-change path: a block learned by a
    coordinator gates the next setup attempt for the same account.
    """
    state = get_rate_limit_state(hass, OWNER)
    state.streak = 2
    state.blocked_until = time.time() + 600
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(return_value=True)

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value.retry_after == 602
    ariston.async_connect.assert_not_awaited()
    assert state.streak == 2  # gated attempts do not advance the streak


async def test_setup_for_other_account_is_not_blocked(hass, entry):
    """A block on one account must not hold back another entry's account."""
    state = get_rate_limit_state(hass, ("other@example.com", OWNER[1]))
    state.blocked_until = time.time() + 600
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(
        side_effect=ConnectionException(429, retry_after=30)
    )

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)

    ariston.async_connect.assert_awaited_once()


async def test_repeated_setup_rate_limit_doubles_cooldown(hass, entry):
    """A second setup 429 after the remembered block expired doubles the wait."""
    state = get_rate_limit_state(hass, OWNER)
    state.streak = 1
    state.blocked_until = time.time() - 10  # expired: this attempt probes
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(
        side_effect=ConnectionException(429, retry_after=30)
    )

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value.retry_after == 602
    assert state.streak == 2
    assert state.last_delay == 600


async def test_setup_first_refresh_rate_limit_is_remembered(hass, entry, device):
    """A 429 on the first refresh is remembered for the next setup attempt."""
    not_ready = ConfigEntryNotReady("first refresh failed")
    not_ready.__cause__ = UpdateFailed(
        "Ariston cloud is rate limiting requests (HTTP 429)", retry_after=302
    )
    not_ready.__cause__.__cause__ = ConnectionException(429, retry_after=60)

    def _failing_coordinator(*args, **kwargs):
        coordinator = MagicMock()
        coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=not_ready)
        coordinator.async_refresh = AsyncMock()
        return coordinator

    ariston = MagicMock()
    ariston.async_connect = AsyncMock(return_value=True)
    ariston.async_hello = AsyncMock(return_value=device)

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        patch(
            "custom_components.ariston.DeviceDataUpdateCoordinator",
            side_effect=_failing_coordinator,
        ),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value.retry_after == 302
    assert get_rate_limit_state(hass, OWNER).streak == 1


async def test_successful_setup_clears_remembered_block(hass, entry, device):
    """An expired remembered streak is reset once setup succeeds."""
    state = get_rate_limit_state(hass, OWNER)
    state.streak = 3
    state.blocked_until = time.time() - 10
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(return_value=True)
    ariston.async_hello = AsyncMock(return_value=device)

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        patch(
            "custom_components.ariston.DeviceDataUpdateCoordinator",
            side_effect=_coordinator_factory(),
        ),
        # The fork's hass fixture here uses a real data dict, so the
        # registry lookups in setup need stubbed registries (as in
        # test_init's service tests). Migration itself is out of scope
        # for this test: only the remembered-block clearing is checked.
        patch("custom_components.ariston.dr.async_get", return_value=MagicMock()),
        patch(
            "custom_components.ariston.async_migrate_entity_unique_ids",
            new=AsyncMock(),
        ),
    ):
        assert await async_setup_entry(hass, entry)

    assert state.streak == 0
    assert state.remaining() == 0
    assert set(entry.runtime_data) == {COORDINATOR, BUS_ERRORS_COORDINATOR}
