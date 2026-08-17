"""Redis token-bucket rate limiter: burst, refill and per-number overrides — against a real
Redis, with a test-controlled clock (no sleeps)."""

from datetime import timedelta

from redis import Redis

from sms.adapters.outbound.redis_.rate_limiter import (
    RateLimitConfig,
    RedisTokenBucketRateLimiter,
)
from sms.domain.model.phone import PhoneNumber
from tests.unit.helpers import MutableClock

NUMBER = PhoneNumber("+14155552672")
OTHER_NUMBER = PhoneNumber("+14155552671")


def test_burst_is_limited_to_mps_and_refills_over_time(redis_client: Redis) -> None:
    clock = MutableClock()
    limiter = RedisTokenBucketRateLimiter(redis_client, RateLimitConfig(default_mps=2), clock)

    assert limiter.try_acquire(NUMBER).allowed is True
    assert limiter.try_acquire(NUMBER).allowed is True

    denied = limiter.try_acquire(NUMBER)
    assert denied.allowed is False
    assert 0 < denied.retry_after_seconds <= 0.5  # rate 2/s -> at most half a second away

    clock.advance(timedelta(seconds=1))
    assert limiter.try_acquire(NUMBER).allowed is True


def test_per_number_override_and_bucket_isolation(redis_client: Redis) -> None:
    clock = MutableClock()
    limiter = RedisTokenBucketRateLimiter(
        redis_client,
        RateLimitConfig(default_mps=4, per_number_mps={NUMBER.value: 1}),
        clock,
    )

    assert limiter.try_acquire(NUMBER).allowed is True
    assert limiter.try_acquire(NUMBER).allowed is False  # override: 1 MPS

    # A different sender number has its own bucket at the default rate.
    assert limiter.try_acquire(OTHER_NUMBER).allowed is True
    assert limiter.try_acquire(OTHER_NUMBER).allowed is True
