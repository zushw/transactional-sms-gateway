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
