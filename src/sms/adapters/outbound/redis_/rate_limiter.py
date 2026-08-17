"""Token-bucket rate limiter in Redis, one bucket per sender number.

Rate = the number's configured MPS; capacity (burst) = one second's worth of tokens. The
bucket math runs atomically in a Lua script so concurrent workers cannot double-spend a
token. Time comes from the injected Clock (passed into the script), keeping the limiter
deterministic in tests and immune to clock skew between Redis and workers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from redis import Redis

from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.clock import Clock
from sms.domain.ports.rate_limiter import AcquireResult

_KEY_PREFIX = "ratelimit:mps:"

# Returns {allowed (0|1), wait_seconds (string, Lua floats are truncated in int replies)}.
_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now_ms = tonumber(ARGV[3])

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = burst
  ts = now_ms
end

local elapsed = math.max(0, now_ms - ts) / 1000.0
tokens = math.min(burst, tokens + elapsed * rate)

local allowed = 0
local wait = 0.0
if tokens >= 1.0 then
  tokens = tokens - 1.0
  allowed = 1
else
  wait = (1.0 - tokens) / rate
end

redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now_ms))
redis.call('PEXPIRE', key, 60000)
return {allowed, tostring(wait)}
"""


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
    default_mps: int
    per_number_mps: dict[str, int] = field(default_factory=dict)

    def mps_for(self, number: PhoneNumber) -> int:
        return self.per_number_mps.get(number.value, self.default_mps)


class RedisTokenBucketRateLimiter:
    def __init__(self, redis: Redis, config: RateLimitConfig, clock: Clock) -> None:
        self._config = config
        self._clock = clock
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    def try_acquire(self, number: PhoneNumber) -> AcquireResult:
        mps = self._config.mps_for(number)
        now_ms = int(self._clock.now().timestamp() * 1000)
        reply = cast(
            "list[object]",
            self._script(keys=[f"{_KEY_PREFIX}{number.value}"], args=[mps, mps, now_ms]),
        )
        allowed = reply[0] == 1
        wait = float(cast("bytes | str | int", reply[1]))
        return AcquireResult(allowed=allowed, retry_after_seconds=0.0 if allowed else wait)
