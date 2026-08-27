"""Rate limiter port: enforces the 10DLC per-number MPS budget before any provider call."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sms.domain.model.phone import PhoneNumber


@dataclass(frozen=True, slots=True)
class AcquireResult:
    allowed: bool
    # When not allowed: how long until a token is expected to be available. Zero when allowed.
    retry_after_seconds: float


class RateLimiter(Protocol):
    def try_acquire(self, number: PhoneNumber) -> AcquireResult:
        """Non-blocking: consumes one send slot for ``number`` or reports when to retry."""
        ...


@dataclass(frozen=True, slots=True)
class ThrottleDecision:
    allowed: bool
    # When not allowed: how long until the blocking window rolls over.
    retry_after_seconds: float


class VerificationThrottle(Protocol):
    def try_consume(self, number: PhoneNumber) -> ThrottleDecision:
        """Consume one verification slot for ``number``, or report when to try again.

        Counts the *destination*, not the caller: the abuse this bounds is aimed at a person's
        handset, and it sits behind a signup form that is usually anonymous.

        Raises ``VerificationUnavailableError`` when the count cannot be taken. Implementations
        must not guess a fallback answer — see the error's own reasoning.
        """
        ...

    def release(self, number: PhoneNumber) -> None:
        """Give back a slot consumed for a send that never happened.

        The ceiling is taken before the accept path runs, so a request the accept path then
        refuses — an unknown sender number, a revocation, a country not served — would otherwise
        spend a real person's budget on the caller's mistake. Best effort by design: failing to
        refund must not turn a 400 into a 500, and the slot expires with its window anyway.
        """
        ...
