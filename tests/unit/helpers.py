"""Shared builders for unit tests."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any

import pytest
import structlog

from sms.domain.model.body import MessageBody
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.message import Message, MessagePurpose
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


def capture_module_events(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType
) -> list[dict[str, Any]]:
    """Capture the events one module's ``_logger`` emits, whatever the global configuration is.

    ``structlog.testing.capture_logs`` cannot be used for this: the production configuration
    sets ``cache_logger_on_first_use``, and a module-level logger that has already been bound
    and cached can never be intercepted again. That makes capture_logs order-dependent — it
    works until some earlier test in the session has made that module log once, and then stops,
    which is a test that reports a problem the code does not have.

    Swapping the module's logger for one carrying its own processor chain does not care what ran
    before. monkeypatch restores the original at teardown.
    """
    events: list[dict[str, Any]] = []

    def record(_logger: Any, _method_name: str, event_dict: Any) -> Any:
        events.append(dict(event_dict))
        # Nothing downstream: the wrapped logger is None, so the event must not be rendered.
        raise structlog.DropEvent

    monkeypatch.setattr(
        module,
        "_logger",
        structlog.wrap_logger(
            None,
            processors=[record],
            # Every level, regardless of the level the global filter happens to be set to.
            wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG),
        ),
    )
    return events


def build_message(
    *,
    body: str = "Your code is 123456",
    urgent: bool = False,
    scheduled_at: datetime | None = None,
    idempotency_key: str = "key-1",
    now: datetime = NOW,
    requester: str = "test-service",
    purpose: MessagePurpose = MessagePurpose.TRANSACTIONAL,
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
        purpose=purpose,
    )
