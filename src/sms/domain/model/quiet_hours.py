"""Quiet-hours window, in the recipient's timezone as informed by the caller — never inferred
from the area code.

The window is a per-country policy, not a constant: the US rule is TCPA/CTIA (8:00-21:00), and
Brazilian carriers work on 9:00-22:00 and treat Sundays as closed. Both are data, so adjusting
one is configuration rather than a code change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sms.domain.errors import InvalidTimezoneError

SUNDAY = 6  # datetime.weekday(): Monday is 0


@dataclass(frozen=True, slots=True)
class QuietHoursPolicy:
    """Sending is allowed from ``start_hour`` (inclusive) to ``end_hour`` (exclusive), on any
    weekday not listed in ``blocked_weekdays`` (``datetime.weekday()`` numbering)."""

    start_hour: int
    end_hour: int
    blocked_weekdays: frozenset[int] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not 0 <= self.start_hour < self.end_hour <= 24:
            raise ValueError("Quiet-hours window requires 0 <= start_hour < end_hour <= 24")
        if any(day not in range(7) for day in self.blocked_weekdays):
            raise ValueError("blocked_weekdays must be datetime.weekday() values (0-6)")
        if len(self.blocked_weekdays) == 7:
            raise ValueError("A policy that blocks every weekday would never open")


# TCPA/CTIA (D-002). Applies to the whole NANP, Canada included.
US_QUIET_HOURS = QuietHoursPolicy(start_hour=8, end_hour=21)

# Brazilian carrier rules. The Sunday block is the conservative reading: the published rule
# targets marketing, and this gateway is transactional-only, so relaxing it is a business
# decision — made by configuration, without touching this file.
BRAZIL_QUIET_HOURS = QuietHoursPolicy(
    start_hour=9, end_hour=22, blocked_weekdays=frozenset({SUNDAY})
)

DEFAULT_QUIET_HOURS = US_QUIET_HOURS

# Kept for callers that still read the US window as a constant.
WINDOW_START_HOUR = US_QUIET_HOURS.start_hour
WINDOW_END_HOUR = US_QUIET_HOURS.end_hour


@dataclass(frozen=True, slots=True)
class RecipientTimezone:
    """IANA timezone name (e.g. 'America/Chicago') provided by the calling service."""

    value: str

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise InvalidTimezoneError("Unknown IANA timezone", {"timezone": self.value}) from exc

    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.value)


def is_window_open(
    now: datetime,
    tz: RecipientTimezone,
    policy: QuietHoursPolicy = DEFAULT_QUIET_HOURS,
) -> bool:
    return _is_open(_to_local(now, tz), policy)


def next_window_open(
    now: datetime,
    tz: RecipientTimezone,
    policy: QuietHoursPolicy = DEFAULT_QUIET_HOURS,
) -> datetime:
    """UTC instant at which sending becomes allowed. Returns ``now`` if already open."""
    local = _to_local(now, tz)
    if _is_open(local, policy):
        return now
    opens_local = local.replace(hour=policy.start_hour, minute=0, second=0, microsecond=0)
    if local.hour >= policy.start_hour:
        # Today's window already started, so the next one is tomorrow's.
        opens_local += timedelta(days=1)
    while opens_local.weekday() in policy.blocked_weekdays:
        opens_local += timedelta(days=1)
    return opens_local.astimezone(UTC)


def _is_open(local: datetime, policy: QuietHoursPolicy) -> bool:
    if local.weekday() in policy.blocked_weekdays:
        return False
    return policy.start_hour <= local.hour < policy.end_hour


def _to_local(now: datetime, tz: RecipientTimezone) -> datetime:
    if now.tzinfo is None:
        raise InvalidTimezoneError("Quiet-hours checks require an aware (UTC) datetime")
    return now.astimezone(tz.zone())
