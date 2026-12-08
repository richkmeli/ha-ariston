"""Tests for HTTP 429 (rate limit) handling in setup and coordinators.

Ported from upstream #558 (coordinators and setup) and #582 (repeated
setup back-off), adapted to the fork: the fork's coordinator keeps its own
retry loop for HTTP 5xx/timeouts and its pending-write verification, so the
429 path is tested through the fork's ``_async_update_with_retry`` wrapper
instead of upstream's ``_async_update_data``.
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
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.ariston import (
    COORDINATOR,
    RATE_LIMIT_UNTIL,
    async_setup_entry,
)
from custom_components.ariston.const import BUS_ERRORS_COORDINATOR, DOMAIN
from custom_components.ariston.coordinator import (
    DeviceDataUpdateCoordinator,
    pad_block_delay,
    rate_limit_retry_after,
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


async def test_short_block_never_polls_sooner_than_interval(mock_hass, mock_device):
    """A short block keeps the normal schedule on a regular poll."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, retry_after=60)
    )

    await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.retry_after is None


async def test_legacy_429_is_reported_as_update_failed(mock_hass, mock_device, caplog):
    """A legacy 429 fails the poll with one concise line, no traceback."""
    coordinator = _coordinator(
        mock_hass, mock_device, ConnectionException(429, b"Requests are blocked")
    )

    with caplog.at_level(logging.ERROR):
        await coordinator.async_refresh()

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.retry_after is None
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
    assert coordinator.last_exception.retry_after == 62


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
    """A 429 on connect waits out the block instead of retrying at once."""
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(
        side_effect=ConnectionException(429, retry_after=120)
    )

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value.retry_after == 122  # padded for timer rounding
    assert hass.data[RATE_LIMIT_UNTIL]["entry-id"][2] == 120
    ariston.async_connect.assert_awaited_once()


async def test_setup_does_not_contact_ariston_while_blocked(hass, entry):
    """A remembered block is honoured before any Ariston call is made."""
    hass.data[RATE_LIMIT_UNTIL] = {
        "entry-id": (
            ("user@example.com", "https://www.ariston-net.remotethermo.com/api/v2/"),
            time.time() + 600,
            600,
        )
    }
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(return_value=True)

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    assert excinfo.value.retry_after == 602
    ariston.async_connect.assert_not_awaited()


async def test_repeated_setup_rate_limit_doubles_cooldown(hass, entry):
    """A second setup 429 after the remembered block expired doubles the wait."""
    hass.data[RATE_LIMIT_UNTIL] = {
        "entry-id": (
            ("user@example.com", "https://www.ariston-net.remotethermo.com/api/v2/"),
            time.time() - 10,  # expired: this attempt runs and hits 429 again
            60,
        )
    }
    ariston = MagicMock()
    ariston.async_connect = AsyncMock(
        side_effect=ConnectionException(429, retry_after=30)
    )

    with (
        patch("custom_components.ariston.Ariston", return_value=ariston),
        pytest.raises(ConfigEntryNotReady) as excinfo,
    ):
        await async_setup_entry(hass, entry)

    # max(30, 2 * 60) = 120, padded.
    assert excinfo.value.retry_after == 122
    assert hass.data[RATE_LIMIT_UNTIL]["entry-id"][2] == 120


async def test_setup_first_refresh_rate_limit_is_remembered(hass, entry, device):
    """A 429 on the first refresh is remembered for the next setup attempt."""
    not_ready = ConfigEntryNotReady("first refresh failed")
    not_ready.__cause__ = UpdateFailed(
        "Ariston cloud is rate limiting requests (HTTP 429)", retry_after=62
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

    assert excinfo.value.retry_after == 62  # already padded by the coordinator
    assert "entry-id" in hass.data[RATE_LIMIT_UNTIL]


async def test_successful_setup_clears_remembered_block(hass, entry, device):
    """An expired remembered block is dropped once setup succeeds."""
    hass.data[RATE_LIMIT_UNTIL] = {
        "entry-id": (
            ("user@example.com", "https://www.ariston-net.remotethermo.com/api/v2/"),
            time.time() - 10,
            60,
        )
    }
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

    assert "entry-id" not in hass.data.get(RATE_LIMIT_UNTIL, {})
    assert set(entry.runtime_data) == {COORDINATOR, BUS_ERRORS_COORDINATOR}
