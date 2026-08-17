from datetime import UTC, datetime

import pytest

from sms.domain.errors import InvalidTimezoneError
from sms.domain.model.quiet_hours import (
    BRAZIL_QUIET_HOURS,
    SUNDAY,
    US_QUIET_HOURS,
    QuietHoursPolicy,
    RecipientTimezone,
    is_window_open,
    next_window_open,
)

CHICAGO = RecipientTimezone("America/Chicago")  # UTC-5 during DST (August)
LOS_ANGELES = RecipientTimezone("America/Los_Angeles")  # UTC-7 during DST
NEW_YORK = RecipientTimezone("America/New_York")


class TestWindowBoundaries:
    def test_759_local_is_closed_and_800_is_open(self) -> None:
        assert is_window_open(datetime(2026, 8, 13, 12, 59, tzinfo=UTC), CHICAGO) is False
        assert is_window_open(datetime(2026, 8, 13, 13, 0, tzinfo=UTC), CHICAGO) is True

    def test_2059_local_is_open_and_2100_is_closed(self) -> None:
        assert is_window_open(datetime(2026, 8, 14, 1, 59, tzinfo=UTC), CHICAGO) is True
        assert is_window_open(datetime(2026, 8, 14, 2, 0, tzinfo=UTC), CHICAGO) is False

    def test_same_instant_differs_across_timezones(self) -> None:
        # 13:30 UTC = 08:30 in Chicago (open) but 06:30 in Los Angeles (closed).
        instant = datetime(2026, 8, 13, 13, 30, tzinfo=UTC)
        assert is_window_open(instant, CHICAGO) is True
        assert is_window_open(instant, LOS_ANGELES) is False


class TestNextWindowOpen:
    def test_open_window_returns_now(self) -> None:
        now = datetime(2026, 8, 13, 15, 0, tzinfo=UTC)
        assert next_window_open(now, CHICAGO) == now

    def test_early_morning_waits_for_8am_same_day(self) -> None:
        now = datetime(2026, 8, 13, 9, 0, tzinfo=UTC)  # 04:00 in Chicago
        assert next_window_open(now, CHICAGO) == datetime(2026, 8, 13, 13, 0, tzinfo=UTC)

    def test_late_evening_waits_for_8am_next_day(self) -> None:
        now = datetime(2026, 8, 14, 2, 30, tzinfo=UTC)  # 21:30 on Aug 13 in Chicago
        assert next_window_open(now, CHICAGO) == datetime(2026, 8, 14, 13, 0, tzinfo=UTC)

    def test_fall_dst_transition_keeps_8am_wall_clock(self) -> None:
        # DST ends in New York on 2026-11-01 at 02:00: clocks go EDT (UTC-4) → EST (UTC-5).
        now = datetime(2026, 11, 1, 12, 30, tzinfo=UTC)  # 07:30 EST, window closed
        assert is_window_open(now, NEW_YORK) is False
        # 08:00 EST that morning is 13:00 UTC (it would be 12:00 UTC the day before, in EDT).
        assert next_window_open(now, NEW_YORK) == datetime(2026, 11, 1, 13, 0, tzinfo=UTC)


class TestValidation:
    def test_unknown_iana_name_is_rejected(self) -> None:
        with pytest.raises(InvalidTimezoneError):
            RecipientTimezone("America/Nowhere")

    def test_naive_datetime_is_rejected(self) -> None:
        with pytest.raises(InvalidTimezoneError):
            is_window_open(datetime(2026, 8, 13, 12, 0), CHICAGO)  # noqa: DTZ001 — naive on purpose


SAO_PAULO = RecipientTimezone("America/Sao_Paulo")  # UTC-3 in August (no DST since 2019)


class TestBrazilPolicy:
    """Brazil is 9:00-22:00 with Sundays closed. The Sunday rule is the part that has no
    US equivalent: the window can no longer open on the next calendar day."""

    def test_window_is_9_to_22_local(self) -> None:
        # 08:59 in Sao Paulo is 11:59 UTC; 09:00 is 12:00 UTC. Thursday.
        assert is_window_open(_sp(2026, 8, 13, 8, 59), SAO_PAULO, BRAZIL_QUIET_HOURS) is False
        assert is_window_open(_sp(2026, 8, 13, 9, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) is True
        assert is_window_open(_sp(2026, 8, 13, 21, 59), SAO_PAULO, BRAZIL_QUIET_HOURS) is True
        assert is_window_open(_sp(2026, 8, 13, 22, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) is False

    def test_sunday_is_closed_all_day(self) -> None:
        midday_sunday = _sp(2026, 8, 16, 12, 0)  # 2026-08-16 is a Sunday
        assert midday_sunday.astimezone(SAO_PAULO.zone()).weekday() == SUNDAY
        assert is_window_open(midday_sunday, SAO_PAULO, BRAZIL_QUIET_HOURS) is False
        # Open under the US policy, which has no weekday rule: the difference is the policy.
        assert is_window_open(midday_sunday, SAO_PAULO, US_QUIET_HOURS) is True

    def test_saturday_night_waits_for_monday_morning(self) -> None:
        # 23:00 Saturday: past the window, and the next day is blocked.
        assert next_window_open(_sp(2026, 8, 15, 23, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) == _sp(
            2026, 8, 17, 9, 0
        )

    def test_sunday_before_opening_still_waits_for_monday(self) -> None:
        # 06:00 Sunday: before start_hour, so the naive answer would be "today at 09:00".
        assert next_window_open(_sp(2026, 8, 16, 6, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) == _sp(
            2026, 8, 17, 9, 0
        )

    def test_sunday_midday_waits_for_monday(self) -> None:
        assert next_window_open(_sp(2026, 8, 16, 12, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) == _sp(
            2026, 8, 17, 9, 0
        )

    def test_friday_night_waits_for_saturday_morning(self) -> None:
        # Saturday is not blocked, so no weekend-long hold.
        assert next_window_open(_sp(2026, 8, 14, 23, 0), SAO_PAULO, BRAZIL_QUIET_HOURS) == _sp(
            2026, 8, 15, 9, 0
        )


class TestPolicyValidation:
    def test_inverted_window_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="start_hour < end_hour"):
            QuietHoursPolicy(start_hour=22, end_hour=9)

    def test_blocking_every_weekday_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="never open"):
            QuietHoursPolicy(start_hour=9, end_hour=22, blocked_weekdays=frozenset(range(7)))

    def test_weekday_out_of_range_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="0-6"):
            QuietHoursPolicy(start_hour=9, end_hour=22, blocked_weekdays=frozenset({7}))


def _sp(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    """A Sao Paulo wall-clock instant, as UTC."""
    return datetime(year, month, day, hour, minute, tzinfo=SAO_PAULO.zone()).astimezone(UTC)
