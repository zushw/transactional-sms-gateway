"""The per-destination ceiling, against a real Redis.

Two windows and, above all, the failure path: what the throttle does when it cannot count is a
decision (D-032), not an accident, so it has a test of its own.
"""

import pytest
from redis import Redis

from sms.adapters.outbound.redis_.verification_throttle import RedisVerificationThrottle
from sms.domain.errors import VerificationUnavailableError
from sms.domain.model.phone import PhoneNumber

PHONE = PhoneNumber("+14155558001")
OTHER = PhoneNumber("+14155558002")


def _throttle(redis_url: str, *, short: int = 5, hourly: int = 15) -> RedisVerificationThrottle:
    return RedisVerificationThrottle(
        Redis.from_url(redis_url), max_per_short_window=short, max_per_hour=hourly
    )


def test_allows_up_to_the_short_ceiling_then_refuses(redis_url: str) -> None:
    throttle = _throttle(redis_url, short=3)

    assert [throttle.try_consume(PHONE).allowed for _ in range(3)] == [True, True, True]

    refused = throttle.try_consume(PHONE)
    assert refused.allowed is False
    assert refused.retry_after_seconds > 0


def test_the_hourly_ceiling_refuses_even_below_the_short_one(redis_url: str) -> None:
    # A slow drip never trips the short window; the hourly one is the reason it exists.
    throttle = _throttle(redis_url, short=100, hourly=2)

    assert throttle.try_consume(OTHER).allowed is True
    assert throttle.try_consume(OTHER).allowed is True
    assert throttle.try_consume(OTHER).allowed is False


def test_the_ceiling_is_per_destination(redis_url: str) -> None:
    throttle = _throttle(redis_url, short=1)
    a, b = PhoneNumber("+14155558003"), PhoneNumber("+14155558004")

    assert throttle.try_consume(a).allowed is True
    assert throttle.try_consume(a).allowed is False
    # b is untouched: one number's abuse must not lock out another person's signup.
    assert throttle.try_consume(b).allowed is True


def test_a_refusal_does_not_consume_a_slot_in_the_other_window(redis_url: str) -> None:
    # Both counters are read before either is written. Otherwise a request refused by the short
    # window would still burn hourly budget, and a burst would exhaust the hour it never used.
    throttle = _throttle(redis_url, short=1, hourly=10)
    phone = PhoneNumber("+14155558005")

    assert throttle.try_consume(phone).allowed is True
    for _ in range(5):
        assert throttle.try_consume(phone).allowed is False

    relaxed = _throttle(redis_url, short=100, hourly=10)
    # Nine left of the hourly ten, not four: the five refusals cost nothing.
    assert [relaxed.try_consume(phone).allowed for _ in range(9)] == [True] * 9
    assert relaxed.try_consume(phone).allowed is False


def test_refuses_when_redis_cannot_be_reached(redis_url: str) -> None:
    """The decision that makes this design honest, pinned.

    A port nothing listens on stands in for an outage. The throttle must raise rather than
    return an allow: an in-memory fallback would start empty and be per process, handing out a
    fresh budget precisely while nothing is watching.
    """
    unreachable = RedisVerificationThrottle(
        Redis.from_url("redis://127.0.0.1:6390/0", socket_connect_timeout=1),
        max_per_short_window=5,
        max_per_hour=15,
    )
    with pytest.raises(VerificationUnavailableError):
        unreachable.try_consume(PHONE)
