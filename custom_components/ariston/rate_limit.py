"""Shared HTTP 429 back-off state for the Ariston integration.

The ariston library tracks a block window per API instance and, for a 429
whose duration cannot be parsed, escalates 60 -> 120 -> 240 -> 480 -> 600 s,
resetting the streak on *any* successful request. In the field that is not
enough (upstream #615): a persistent block with a short or unparsable
duration makes the integration probe the cloud every poll interval forever,
logging a warning each time, and a success on an unrelated endpoint resets
the library streak so the cycle restarts from the shortest cooldown.

This module keeps one remembered back-off per Ariston account and API URL,
shared by every coordinator and config entry for that account (and by setup
and the config flow), for the lifetime of the Home Assistant process:

- Consecutive 429s without an intervening successful main poll escalate
  300 -> 600 -> 1200 -> 2400 -> 3600 s, then stay at one probe per hour.
- A server-provided duration (``Retry-After`` / "blocked for N seconds",
  surfaced by the library as ``ConnectionException.retry_after``) is never
  violated: the wait is at least that long, even above the 3600 s cap. The
  escalation is only a floor, so a block that keeps answering "60 seconds"
  still backs off instead of probing every minute.
- While a block is remembered, polls and writes are refused locally: no
  network request, no warning log, no streak increment. Only the first
  probe after the deadline can extend the streak.
- The streak resets only on a successful main-coordinator poll (or a
  successful setup, which includes one). A bus-errors/energy success or a
  successful write does not reset it: those endpoints can succeed while the
  plant endpoint stays blocked, which is exactly the reset loop in #615.
- A small upward-only jitter (at most 30 s) spreads probes from separate
  Home Assistant instances sharing one account; it never shortens a wait.

The state deliberately lives in ``hass.data`` only, not on disk. It survives
config-entry reloads, options changes and reauth for the same account, but
not a Home Assistant restart: after a restart the integration makes exactly
one probe, and if the block persists the escalation restarts from 300 s.
Persisting it would risk a stale lockout (account unblocked meanwhile,
credentials fixed, clock skew) for at most one saved request per restart.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant

from ariston.ariston_api import ConnectionException
from ariston.const import ARISTON_API_URL

from .const import API_URL_SETTING, DOMAIN

# Home Assistant schedules a coordinator's next refresh from the loop time
# truncated to whole seconds, so a timer can fire up to a second early. Pad
# every delay reported for a block so the retry lands after the block ends,
# instead of being skipped by the client and pushed back a full interval.
# (Upstream #558.)
RATE_LIMIT_MARGIN_SECONDS = 2

# First remembered cooldown and the cap for our own escalation. A longer
# server-provided duration is always honoured above the cap.
RATE_LIMIT_BASE_SECONDS = 300
RATE_LIMIT_MAX_SECONDS = 3600
RATE_LIMIT_JITTER_MAX_SECONDS = 30

RATE_LIMIT_STATE_KEY = f"{DOMAIN}_rate_limit_state"

# A block belongs to an account on an endpoint: reauthentication can change
# either while keeping the entry ID, and a block on the old account or
# endpoint must not hold back the new one. Entries for the same account
# share one state, because the cloud blocks the account, not the device.
RateLimitOwner = tuple[str, str]


def pad_block_delay(retry_after: float) -> float:
    """Return retry_after rounded up, plus a margin for timer rounding."""
    return math.ceil(retry_after) + RATE_LIMIT_MARGIN_SECONDS


def _find_rate_limit(error: BaseException | None) -> ConnectionException | None:
    """Return the Ariston 429 in error or its cause chain, if any.

    The client wraps a 429 raised during login in an empty
    ConnectionException, so the status is only on error.__cause__.
    (Upstream #558.)
    """
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ConnectionException) and error.args[:1] == (429,):
            return error
        error = error.__cause__
    return None


def rate_limit_retry_after(error: BaseException, api: Any = None) -> float | None:
    """Return seconds to wait if error is an Ariston 429, else None.

    The delay comes from a retry_after attribute on the exception when the
    client provides one (ariston >= 0.19.21), otherwise from the client's own
    block deadline (AristonAPI._blocked_until), which it sets from the block
    duration in the 429 body. 0 means rate limited with no known duration:
    the caller must still back off (see RateLimitState.register).
    (Upstream #558, adapted: the fork reads the deadline from the device's
    API instance when available, else from the Ariston client passed in.)
    """
    if (rate_limit := _find_rate_limit(error)) is None:
        return None
    if (retry_after := getattr(rate_limit, "retry_after", None)) is not None:
        return max(0.0, float(retry_after))
    blocked_until = getattr(api, "_blocked_until", None)
    if isinstance(blocked_until, (int, float)):
        return max(0.0, blocked_until - time.time())
    return 0.0


def _jitter_seconds(delay: float) -> float:
    """Return an upward-only jitter of at most 30 s (5% of the delay)."""
    return random.uniform(0, min(RATE_LIMIT_JITTER_MAX_SECONDS, delay * 0.05))


@dataclass
class RateLimitState:
    """Remembered 429 back-off for one Ariston account and API URL."""

    streak: int = 0
    blocked_until: float = 0.0
    last_delay: float = 0.0

    def remaining(self, now: float | None = None) -> float:
        """Return seconds left on the remembered block, 0 when not blocked."""
        return max(0.0, self.blocked_until - (time.time() if now is None else now))

    def register(self, retry_after: float, now: float | None = None) -> float:
        """Record a 429 and return the seconds to wait before probing again.

        ``retry_after`` is the server-provided duration, 0 when unknown.
        A 429 reported while a block is already remembered (a concurrent
        coordinator, a write racing the poll) belongs to the same episode:
        it does not advance the streak, it only extends the deadline when
        the server now asks for a longer wait than the one remembered.
        """
        current = time.time() if now is None else now
        known = max(0.0, retry_after or 0.0)
        if (remaining := self.remaining(current)) > 0:
            if known > remaining:
                self.blocked_until = current + known
                self.last_delay = known
                return known
            return remaining
        self.streak += 1
        escalation = min(
            RATE_LIMIT_MAX_SECONDS,
            RATE_LIMIT_BASE_SECONDS * (2 ** (self.streak - 1)),
        )
        delay = max(known, escalation)
        delay += _jitter_seconds(delay)
        self.blocked_until = current + delay
        self.last_delay = delay
        return delay

    def record_success(self) -> bool:
        """Reset the streak after a real success; return whether it mattered.

        Only a successful main poll (or setup, which contains one) may call
        this. See the module docstring for why secondary endpoints and
        writes must not reset the streak.
        """
        was_blocked = self.streak > 0 or self.blocked_until > 0
        self.streak = 0
        self.blocked_until = 0.0
        self.last_delay = 0.0
        return was_blocked

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return a diagnostics-safe view (no account identifiers)."""
        return {
            "streak": self.streak,
            "blocked_seconds_remaining": round(self.remaining(now)),
            "last_delay_seconds": round(self.last_delay),
        }


def owner_for_entry(entry: Any) -> RateLimitOwner:
    """Return the (account, API URL) a config entry talks to."""
    data = getattr(entry, "data", None)
    if not isinstance(data, dict):
        return ("", ARISTON_API_URL)
    return (
        str(data.get(CONF_USERNAME, "") or ""),
        str(data.get(API_URL_SETTING, ARISTON_API_URL) or ARISTON_API_URL),
    )


def get_rate_limit_state(hass: HomeAssistant, owner: RateLimitOwner) -> RateLimitState:
    """Return the shared back-off state for owner, creating it on first use.

    Falls back to a throwaway state when hass.data is not a real dict
    (unit-test doubles), so callers never fail on the registry itself; the
    coordinator keeps the returned object, so its own back-off still works.
    """
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return RateLimitState()
    states = data.setdefault(RATE_LIMIT_STATE_KEY, {})
    if not isinstance(states, dict):
        return RateLimitState()
    state = states.get(owner)
    if not isinstance(state, RateLimitState):
        state = RateLimitState()
        states[owner] = state
    return state
