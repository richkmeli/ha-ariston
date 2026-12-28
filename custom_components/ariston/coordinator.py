from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from ariston.ariston_api import ConnectionException
from ariston.base_device import AristonBaseDevice
from ariston.const import DeviceProperties, EvoDeviceProperties
from ariston.lux_device import AristonLuxDevice

from .const import COORDINATOR, DOMAIN, MIN_SCAN_INTERVAL_SECONDS
from .rate_limit import (
    RateLimitState,
    get_rate_limit_state,
    owner_for_entry,
    pad_block_delay,
    rate_limit_retry_after,
)

# Re-exported for the setup code and tests that import them from here.
__all__ = [
    "DEVICE_WRITE_PROPS",
    "DeviceDataUpdateCoordinator",
    "PendingWrite",
    "is_auth_error",
    "pad_block_delay",
    "rate_limit_retry_after",
]

_LOGGER = logging.getLogger(__name__)

# Retryable HTTP status codes, retried inside the poll with a short backoff.
# 429 is NOT in here: the ariston library (0.19.21+) already sleeps out the
# block window and retries once, and a 429 that still reaches us is reported
# as a paced UpdateFailed (see rate_limit_retry_after) instead of being
# slept on again inside the poll.
RETRYABLE_STATUS_CODES = {500, 502, 503, 504}
# Authentication failures must trigger a reauth flow instead of retrying.
AUTH_ERROR_STATUS_CODES = {401, 403}
AUTH_ERROR_MESSAGES = ("invalid token", "login failed")
# Max retries for non-rate-limit errors
MAX_RETRIES = 3
# Base delay for retries (seconds)
BASE_RETRY_DELAY = 10
# How often the (rarely changing) plant settings are refreshed
SETTINGS_REFRESH_INTERVAL = timedelta(minutes=10)

# Write prop -> (device attribute holding the confirmed value,
#                device method that (re)issues the write)
DEVICE_WRITE_PROPS: dict[str, tuple[str, str]] = {
    "temperature": (
        "water_heater_target_temperature",
        "async_set_water_heater_temperature",
    ),
    "operation_mode": (
        "water_heater_current_mode_text",
        "async_set_water_heater_operation_mode",
    ),
    "power": (
        "water_heater_power_value",
        "async_set_power",
    ),
}


def is_auth_error(error: ConnectionException) -> bool:
    """Return whether a connection error means the credentials are invalid."""
    status = error.args[0] if error.args else None
    if isinstance(status, int) and status in AUTH_ERROR_STATUS_CODES:
        return True
    message = str(error).lower()
    return any(fragment in message for fragment in AUTH_ERROR_MESSAGES)


@dataclass
class PendingWrite:
    """A write whose effect still has to show up in a regular poll.

    ``after_update_sequence`` is the coordinator poll counter at write time:
    only a poll that *started* after the write can confirm it, because a
    poll already in flight may still carry pre-write state (and setters
    mutate the device cache). Upstream #488.
    """

    prop: str
    expected: Any
    tries: int = 0
    max_tries: int = 3
    after_update_sequence: int = 0


class DeviceDataUpdateCoordinator(DataUpdateCoordinator[None]):
    """Manages polling for state changes from the device."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: AristonBaseDevice,
        scan_interval_seconds: int,
        coordinator_name: str,
        async_update_state: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        """Initialize the data update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}-{device.name}-{coordinator_name}",
            update_interval=timedelta(
                seconds=max(scan_interval_seconds, MIN_SCAN_INTERVAL_SECONDS)
            ),
            update_method=self._async_update_and_verify,
        )

        self.device = device
        self.coordinator_name = coordinator_name
        self._async_device_update = self._async_update_with_retry(async_update_state)
        self.pending_writes: dict[str, PendingWrite] = {}
        self.rated_power_w: int | None = None
        self._last_settings_refresh: datetime | None = None
        self._in_first_refresh = False
        # Incremented before each poll starts; pending writes are only
        # verified against polls with a higher sequence. Upstream #488.
        self.update_sequence = 0
        # Serializes initial writes, verification retries and the Nuos
        # Split reduced-temperature write so commands land in send order.
        self._write_lock = asyncio.Lock()
        # Remembered 429 back-off, shared with every coordinator and entry
        # for the same Ariston account (see rate_limit.py).
        self.rate_limit: RateLimitState = get_rate_limit_state(
            hass, owner_for_entry(entry)
        )

    def _rate_limit_error(self, remaining: float) -> HomeAssistantError:
        """Build the honest error for a command refused by the 429 gate."""
        minutes = max(1, math.ceil(remaining / 60))
        return HomeAssistantError(
            "Ariston cloud is rate limiting requests (HTTP 429); "
            f"the command was not sent, try again in about {minutes} minutes"
        )

    async def async_guarded_write(
        self, write: Callable[[], Coroutine[Any, Any, None]]
    ) -> None:
        """Send one device command unless a 429 block is remembered.

        During a block the command is refused locally instead of hitting
        the cloud (or the library's own block window) again: automations
        retrying every minute must not keep the account blocked. A 429
        from the command itself is remembered in the shared back-off and
        reported as a plain Home Assistant error, not a raw library
        exception. The command is never queued silently: the caller is
        told it was not sent.
        """
        if (remaining := self.rate_limit.remaining()) > 0:
            raise self._rate_limit_error(remaining)
        try:
            await write()
        except Exception as err:
            api = getattr(self.device, "api", None)
            if (retry_after := rate_limit_retry_after(err, api)) is not None:
                delay = self.rate_limit.register(retry_after)
                _LOGGER.warning(
                    "Rate limited by Ariston API (429) on write; "
                    "backing off for %s seconds (streak %s)",
                    round(delay),
                    self.rate_limit.streak,
                )
                raise self._rate_limit_error(delay) from err
            raise

    async def async_apply_write(
        self,
        prop: str,
        expected: Any,
        write: Callable[[], Coroutine[Any, Any, None]],
        *,
        verify: bool = True,
    ) -> None:
        """Send a write in order and verify it on a later poll.

        Any older pending write for the same prop is superseded, but only
        once the new command was actually sent: a command refused by the
        429 gate leaves the older verification in place. With
        ``verify=False`` the command is still ordered but not verified
        (e.g. a temperature set while BOOST enforces its own setpoint).
        """
        async with self._write_lock:
            await self.async_guarded_write(write)
            self.pending_writes.pop(prop, None)
            if verify:
                self.pending_writes[prop] = PendingWrite(
                    prop=prop,
                    expected=expected,
                    after_update_sequence=self.update_sequence,
                )

    async def async_set_item_by_id(self, item_id: str, value: float, zone: int) -> None:
        """Apply a GALEVO service write in order with matching DHW writes.

        Zone 0 addresses device-level properties; a DHW temperature/mode
        write there supersedes any pending verification of the same
        setting, so the two must not race. Upstream #488.
        """
        dhw_props = {
            DeviceProperties.DHW_TEMP: "temperature",
            DeviceProperties.DHW_MODE: "operation_mode",
        }
        if zone == 0 and (prop := dhw_props.get(item_id)) is not None:
            async with self._write_lock:
                await self.async_guarded_write(
                    lambda: self.device.async_set_item_by_id(item_id, value, zone)
                )
                self.pending_writes.pop(prop, None)
            return
        await self.async_guarded_write(
            lambda: self.device.async_set_item_by_id(item_id, value, zone)
        )

    async def async_set_reduced_temperature(self, value: float) -> None:
        """Set Nuos Split reduced temperature in write order.

        The command also writes the comfort value, so a pending comfort
        temperature verification must wait for a poll started after it.
        Upstream #488.
        """
        async with self._write_lock:
            await self.async_guarded_write(
                lambda: self.device.async_set_water_heater_reduced_temperature(value)
            )
            if pending := self.pending_writes.get("temperature"):
                pending.after_update_sequence = self.update_sequence

    async def async_config_entry_first_refresh(self) -> None:
        """First refresh during setup; marks it for the 429 delay rule."""
        self._in_first_refresh = True
        try:
            await super().async_config_entry_first_refresh()
        finally:
            self._in_first_refresh = False

    def _reported_rate_limit_delay(self, delay: float) -> float | None:
        """Return the retry_after to report for a block, or None for default.

        On the config entry's first refresh, Home Assistant would otherwise
        retry setup after its own short back-off, so the padded delay is
        always passed on. Every other refresh only ever slows down: a block
        shorter than the scan interval keeps the normal schedule (the
        remembered gate still refuses manual refreshes and writes until it
        expires), a longer one pushes the next poll past the block.
        (Upstream #558 pacing rule, delay now from the remembered back-off.)
        """
        padded = pad_block_delay(delay)
        if self._in_first_refresh:
            return padded
        interval = self.update_interval.total_seconds() if self.update_interval else 0
        return padded if padded > interval else None

    def _register_rate_limit(self, retry_after: float) -> float:
        """Remember a 429 in the shared back-off and log it once."""
        delay = self.rate_limit.register(retry_after)
        _LOGGER.warning(
            "Rate limited by Ariston API (429); backing off for %s seconds "
            "(streak %s, server duration %s)",
            round(delay),
            self.rate_limit.streak,
            f"{round(retry_after)}s" if retry_after else "unknown",
        )
        return delay

    async def _async_update_and_verify(self) -> None:
        """Poll the device, refresh settings and verify pending writes.

        Verification rides on the regular poll, so no extra API reads are
        needed. Settings are read from a separate endpoint and are refreshed
        at most every :data:`SETTINGS_REFRESH_INTERVAL`.
        """
        self.update_sequence += 1
        poll_sequence = self.update_sequence
        await self._async_device_update()
        # Only the main coordinator owns plant settings and entity writes.
        if self.coordinator_name != COORDINATOR:
            return
        await self._async_refresh_settings()
        await self._async_check_pending_writes(poll_sequence)

    async def _async_refresh_settings(self) -> None:
        """Refresh plant settings without making the poll fail.

        ``async_update_state`` only refreshes the plant data. Setpoint limits,
        anti-legionella and similar values live in ``plant_settings`` and would
        otherwise stay frozen until the config entry is reloaded.
        """
        update_settings = getattr(self.device, "async_update_settings", None)
        if update_settings is None or self.rate_limit.remaining() > 0:
            return

        now = datetime.now(UTC)
        if (
            self._last_settings_refresh is not None
            and now - self._last_settings_refresh < SETTINGS_REFRESH_INTERVAL
        ):
            return

        self._last_settings_refresh = now
        try:
            await update_settings()
        except Exception as err:  # noqa: BLE001 - settings are optional
            # A 429 here still means the account is blocked: remember it so
            # the next poll and any write are gated instead of probing.
            api = getattr(self.device, "api", None)
            if (retry_after := rate_limit_retry_after(err, api)) is not None:
                self._register_rate_limit(retry_after)
            else:
                _LOGGER.debug("Unable to refresh %s settings: %s", self.name, err)

    def _pending_write_readback(self, prop: str, read_attr: str) -> Any:
        """Return the polled value for a pending write, or None to wait.

        A missing/partial readback (None, UNKNOWN mode, non-finite
        temperature, getter failing on partial data) is not a mismatch:
        verification waits for the next poll instead of retrying blind.
        Upstream #488.
        """
        if prop == "temperature" and isinstance(self.device, AristonLuxDevice):
            # The displayed target is the maximum in BOOST mode; the
            # requested temperature is what the setter changes.
            data = getattr(self.device, "data", None)
            actual = (
                data.get(EvoDeviceProperties.REQ_TEMP)
                if isinstance(data, dict)
                else None
            )
        else:
            try:
                actual = getattr(self.device, read_attr)
            except (LookupError, TypeError):
                return None
        if prop == "operation_mode":
            return actual if isinstance(actual, str) and actual != "UNKNOWN" else None
        if prop == "temperature":
            if isinstance(actual, bool) or not isinstance(actual, (int, float)):
                return None
            return actual if math.isfinite(actual) else None
        return actual

    def _pending_write_matches(self, actual: Any, expected: Any) -> bool:
        """Compare readback with the written value.

        Temperatures allow half the device step of rounding (upstream
        #488); everything else, including power booleans, is exact.
        """
        if (
            isinstance(actual, bool)
            or isinstance(expected, bool)
            or not isinstance(actual, (int, float))
            or not isinstance(expected, (int, float))
        ):
            return actual == expected
        step = getattr(self.device, "water_heater_temperature_step", None)
        if (
            not isinstance(step, (int, float))
            or isinstance(step, bool)
            or not 0 < step < math.inf
        ):
            decimals = getattr(self.device, "water_heater_temperature_decimals", None)
            step = (
                10.0**-decimals
                if isinstance(decimals, int)
                and not isinstance(decimals, bool)
                and decimals >= 0
                else 0
            )
        return math.isclose(actual, expected, rel_tol=0, abs_tol=step / 2 + 1e-9)

    async def _async_check_pending_writes(
        self, poll_sequence: int | None = None
    ) -> None:
        """Check pending writes against freshly polled device state.

        Match: clear. Mismatch with tries left: write again. Out of tries:
        warn and give up, so verification can never become a write loop.
        Writes are only checked against a poll that started after them,
        and a retry never overtakes an initial write still in flight.
        Upstream #488, adapted to the fork's pending-write mechanism
        (which also covers the power switch).
        """
        if (
            not self.pending_writes
            or self._write_lock.locked()
            or self.rate_limit.remaining() > 0
        ):
            # During a remembered 429 block verification simply waits for
            # the first successful poll after it, like everything else.
            return
        async with self._write_lock:
            for prop, pending in list(self.pending_writes.items()):
                if (
                    poll_sequence is not None
                    and poll_sequence <= pending.after_update_sequence
                ):
                    continue
                accessors = DEVICE_WRITE_PROPS.get(prop)
                if accessors is None:
                    _LOGGER.warning(
                        "No verification accessor for pending write %s; dropping it",
                        prop,
                    )
                    del self.pending_writes[prop]
                    continue

                read_attr, write_attr = accessors
                try:
                    exposed = hasattr(self.device, read_attr)
                except (LookupError, TypeError):
                    # Partial poll data: wait for the next cycle.
                    continue
                if not exposed and not (
                    prop == "temperature" and isinstance(self.device, AristonLuxDevice)
                ):
                    # Device type does not expose this property.
                    del self.pending_writes[prop]
                    continue
                actual = self._pending_write_readback(prop, read_attr)
                if actual is None:
                    continue

                if self._pending_write_matches(actual, pending.expected):
                    del self.pending_writes[prop]
                    continue

                if pending.tries >= pending.max_tries:
                    _LOGGER.warning(
                        "Write verification for %s gave up after %s tries "
                        "(device stayed at %s, expected %s)",
                        prop,
                        pending.tries,
                        actual,
                        pending.expected,
                    )
                    del self.pending_writes[prop]
                    continue

                pending.tries += 1
                try:
                    await getattr(self.device, write_attr)(pending.expected)
                except Exception as err:  # noqa: BLE001 - a failed retry must never kill polling
                    retry_after = rate_limit_retry_after(
                        err, getattr(self.device, "api", None)
                    )
                    if retry_after is not None:
                        # Remember the block and pace the next poll past it
                        # instead of retrying the write on every cycle.
                        delay = self._register_rate_limit(retry_after)
                        raise UpdateFailed(
                            "Ariston cloud is rate limiting requests (HTTP 429)",
                            retry_after=self._reported_rate_limit_delay(delay),
                        ) from None
                    _LOGGER.warning(
                        "Retry write for %s failed (%s); trying again next poll",
                        prop,
                        err,
                    )
                finally:
                    pending.after_update_sequence = self.update_sequence

    def _async_update_with_retry(
        self, async_update_state: Callable[[], Coroutine[Any, Any, None]]
    ):
        """Return an update method that handles rate limiting and retries with exponential backoff."""

        async def _wrapped_update() -> None:
            last_exception: Exception | None = None

            for attempt in range(MAX_RETRIES + 1):
                # Remembered 429 block: refuse locally, without contacting
                # the cloud, logging a warning or advancing the streak.
                # Checked before every attempt, so it also covers the other
                # coordinators, manual refreshes, reloads and this poll's
                # own 5xx retries while the account is known to be blocked.
                if (remaining := self.rate_limit.remaining()) > 0:
                    _LOGGER.debug(
                        "Skipping %s poll: Ariston 429 back-off for another "
                        "%s seconds (streak %s)",
                        self.name,
                        round(remaining),
                        self.rate_limit.streak,
                    )
                    raise UpdateFailed(
                        "Ariston cloud is rate limiting requests (HTTP 429)",
                        retry_after=self._reported_rate_limit_delay(remaining),
                    )
                try:
                    await async_update_state()
                    # Only the main poll proves the plant endpoint is back:
                    # a bus-errors/energy success must not reset the streak
                    # while the main endpoint stays blocked (upstream #615).
                    if self.coordinator_name == COORDINATOR and (
                        self.rate_limit.record_success()
                    ):
                        _LOGGER.info(
                            "Ariston API recovered from rate limiting (429); "
                            "normal polling resumed"
                        )
                    return
                except ConnectionException as err:
                    last_exception = err
                    if is_auth_error(err):
                        _LOGGER.warning(
                            "Authentication error communicating with Ariston API: %s",
                            err,
                        )
                        raise ConfigEntryAuthFailed(
                            f"Authentication failed: {err}"
                        ) from err

                    # Rate limit (429): never retry inside the poll. The
                    # library may already have slept out a known block and
                    # retried once; a 429 that still reaches us means the
                    # block is still active. Remember it in the shared
                    # back-off (escalating while no main poll succeeds, even
                    # when the server duration is short or unknown) and
                    # report a paced UpdateFailed, without a traceback.
                    # (Upstream #558, #615.)
                    api = getattr(self.device, "api", None)
                    if (retry_after := rate_limit_retry_after(err, api)) is not None:
                        delay = self._register_rate_limit(retry_after)
                        raise UpdateFailed(
                            "Ariston cloud is rate limiting requests (HTTP 429)",
                            retry_after=self._reported_rate_limit_delay(delay),
                        ) from err

                    status_code = err.args[0] if err.args else None

                    if status_code in RETRYABLE_STATUS_CODES:
                        # Server errors - shorter exponential backoff
                        delay = min(BASE_RETRY_DELAY * (2**attempt), 60)
                        _LOGGER.warning(
                            "Ariston API server error (%s), retrying in %d seconds (attempt %d/%d)",
                            status_code,
                            delay,
                            attempt + 1,
                            MAX_RETRIES + 1,
                        )

                        if attempt < MAX_RETRIES:
                            await asyncio.sleep(delay)
                            continue
                    # Non-retryable error or max retries exceeded
                    raise UpdateFailed(
                        f"Error communicating with Ariston API: {err}"
                    ) from err
                except TimeoutError as err:
                    last_exception = err
                    _LOGGER.warning(
                        "Timeout communicating with Ariston API (attempt %d/%d)",
                        attempt + 1,
                        MAX_RETRIES + 1,
                    )
                    if attempt < MAX_RETRIES:
                        delay = min(BASE_RETRY_DELAY * (2**attempt), 60)
                        await asyncio.sleep(delay)
                        continue
                    raise UpdateFailed(
                        f"Timeout communicating with Ariston API: {err}"
                    ) from err
                except Exception as err:
                    # Unexpected errors - don't retry
                    _LOGGER.exception("Unexpected error communicating with Ariston API")
                    raise UpdateFailed(
                        f"Unexpected error communicating with Ariston API: {err}"
                    ) from err

            # All retries exhausted
            raise UpdateFailed(
                f"Max retries exceeded communicating with Ariston API: {last_exception}"
            ) from last_exception

        return _wrapped_update
