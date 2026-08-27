"""Per-destination ceiling for verification codes, counted in Redis.

Two windows at once — a short one and an hourly one — because either alone is the wrong shape.
The short window is what stops a burst at a single handset; the hourly one is what stops a slow
drip that never trips the short one. The numbers come from the calling service's own login
limiter rather than from a guess (D-032).

**No fallback.** When Redis cannot answer, the send is refused. An in-memory counter was
considered and rejected: it starts empty on every outage and lives per process, so it would hand
out a fresh budget to each container exactly when nothing is watching — a limit in the shape of
the code and not in its behaviour. The cost of refusing is real and accepted, and it is why the
refusal is a measured event rather than a silent one.

Fixed windows, not sliding: a burst straddling a boundary can reach twice the short limit inside
a few seconds. The hourly window is what bounds that, and the alternative — a sliding log per
destination — buys precision this ceiling does not need.
"""

from __future__ import annotations

from typing import cast

import structlog
from redis import Redis
from redis.exceptions import RedisError

from sms.domain.errors import VerificationUnavailableError
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.rate_limiter import ThrottleDecision

# Never below zero: a refund without a matching consume would hand out free budget, and the
# script is the only place that can guarantee the pair stays consistent.
_RELEASE_LUA = """
for i = 1, 2 do
  if tonumber(redis.call('GET', KEYS[i]) or '0') > 0 then
    redis.call('DECR', KEYS[i])
  end
end
return 1
"""

_logger = structlog.get_logger(__name__)

_KEY_PREFIX = "verify:"
SHORT_WINDOW_SECONDS = 600
HOUR_WINDOW_SECONDS = 3600

# Reads both counters before touching either, so a request refused by one window does not
# consume a slot in the other. Returns {allowed (0|1), retry_after_seconds}.
_THROTTLE_LUA = """
local short_limit = tonumber(ARGV[1])
local hour_limit = tonumber(ARGV[2])
local short_ttl = tonumber(ARGV[3])
local hour_ttl = tonumber(ARGV[4])

local short_count = tonumber(redis.call('GET', KEYS[1]) or '0')
local hour_count = tonumber(redis.call('GET', KEYS[2]) or '0')

if short_count >= short_limit then
  local ttl = redis.call('TTL', KEYS[1])
  if ttl < 0 then ttl = short_ttl end
  return {0, ttl}
end
if hour_count >= hour_limit then
  local ttl = redis.call('TTL', KEYS[2])
  if ttl < 0 then ttl = hour_ttl end
  return {0, ttl}
end

if redis.call('INCR', KEYS[1]) == 1 then redis.call('EXPIRE', KEYS[1], short_ttl) end
if redis.call('INCR', KEYS[2]) == 1 then redis.call('EXPIRE', KEYS[2], hour_ttl) end
return {1, 0}
"""


class RedisVerificationThrottle:
    def __init__(self, redis: Redis, max_per_short_window: int, max_per_hour: int) -> None:
        self._max_per_short_window = max_per_short_window
        self._max_per_hour = max_per_hour
        self._script = redis.register_script(_THROTTLE_LUA)
        self._release_script = redis.register_script(_RELEASE_LUA)

    @staticmethod
    def _keys(number: PhoneNumber) -> list[str]:
        return [f"{_KEY_PREFIX}10m:{number.value}", f"{_KEY_PREFIX}1h:{number.value}"]

    def try_consume(self, number: PhoneNumber) -> ThrottleDecision:
        try:
            reply = cast(
                "list[object]",
                self._script(
                    keys=self._keys(number),
                    args=[
                        self._max_per_short_window,
                        self._max_per_hour,
                        SHORT_WINDOW_SECONDS,
                        HOUR_WINDOW_SECONDS,
                    ],
                ),
            )
        except RedisError as exc:
            # Deliberately not degraded into an allow or a local count — see the module
            # docstring. The masked number is not attached: the caller's own error carries it.
            raise VerificationUnavailableError(
                "The verification ceiling could not be counted, so the send was refused"
            ) from exc

        allowed = reply[0] == 1
        retry_after = float(cast("bytes | str | int", reply[1]))
        return ThrottleDecision(
            allowed=allowed, retry_after_seconds=0.0 if allowed else retry_after
        )

    def release(self, number: PhoneNumber) -> None:
        try:
            self._release_script(keys=self._keys(number))
        except RedisError:
            # Best effort, as the port says. Raising here would replace the caller's real error
            # — an unknown sender number, say — with a 503 about the refund, which is worse than
            # a slot that expires on its own within the window.
            _logger.warning("verification_slot_release_failed", to=number.value)
