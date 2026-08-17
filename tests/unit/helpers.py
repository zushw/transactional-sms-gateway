"""Shared builders for unit tests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sms.domain.model.body import MessageBody
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.message import Message
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.quiet_hours import RecipientTimezone

NOW = datetime(2026, 8, 13, 15, 0, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class FixedClock:
    """Deterministic Clock implementation for tests."""

    fixed: datetime = NOW

    def now(self) -> datetime:
        return self.fixed


class MutableClock:
    """Clock that tests can advance manually (e.g. token-bucket refill)."""

    def __init__(self, start: datetime = NOW) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current += delta


def build_message(
    *,
    body: str = "Your code is 123456",
    urgent: bool = False,
    scheduled_at: datetime | None = None,
    idempotency_key: str = "key-1",
    now: datetime = NOW,
    requester: str = "test-service",
) -> Message:
    return Message.create(
        id=MessageId.new(),
        to=PhoneNumber("+14155552671"),
        from_number=PhoneNumber("+14155552672"),
        body=MessageBody(body),
        urgent=urgent,
        recipient_timezone=RecipientTimezone("America/Chicago"),
        idempotency_key=IdempotencyKey(idempotency_key),
        request_fingerprint="f" * 64,
        requester=requester,
        price_per_segment_usd=Decimal("0.0079"),
        now=now,
        scheduled_at=scheduled_at,
    )
