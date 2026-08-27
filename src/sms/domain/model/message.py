"""Message entity and its delivery state machine.

State machine (see docs/design.md):

    held ──────────┐
      │            ▼
      │→ canceled  queued → sending → sent → delivered
           ▲         │        │         ├──→ undelivered
           └─────────┘        └→ failed ┘

Internal transitions (driven by our code) raise ``InvalidStateTransitionError`` on misuse —
that is a programmer error. Provider-driven transitions (webhooks) go through
``apply_provider_status`` which *never* raises: duplicated and out-of-order delivery reports
are expected, so an invalid/retroactive transition is reported back as not-applied and the
caller records it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sms.domain.errors import InvalidStateTransitionError
from sms.domain.model.body import Encoding, MessageBody
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.quiet_hours import RecipientTimezone


class MessagePurpose(StrEnum):
    """Why a message exists, which is what decides whether the consent gate applies to it.

    This is not a label for reporting. Both consent checks — the one at acceptance and the
    worker's re-check before the provider call — read it, and a message a caller could mark
    freely would be a consent bypass with a boolean for a lock. It is therefore set by the use
    case that composed the body, never by a field the caller sends.
    """

    TRANSACTIONAL = "transactional"
    # A one-time code, composed by this gateway from its own template. Exempt from *needing*
    # consent, because the recipient typed the number seconds ago and the disclosure required
    # at that moment is shown by whoever collected it. Never exempt from a revocation: STOP is
    # absolute for the carrier, and the provider refuses the send anyway (D-025 — a permanent
    # opt-out error from the provider records the revocation in the trail).
    VERIFICATION = "verification"


class MessageStatus(StrEnum):
    HELD = "held"
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    DELIVERED = "delivered"
    UNDELIVERED = "undelivered"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_STATUSES = frozenset(
    {
        MessageStatus.DELIVERED,
        MessageStatus.UNDELIVERED,
        MessageStatus.FAILED,
        MessageStatus.CANCELED,
    }
)

_ALLOWED_TRANSITIONS = frozenset(
    {
        (MessageStatus.HELD, MessageStatus.QUEUED),
        (MessageStatus.HELD, MessageStatus.CANCELED),
        (MessageStatus.QUEUED, MessageStatus.CANCELED),
        (MessageStatus.QUEUED, MessageStatus.SENDING),
        (MessageStatus.SENDING, MessageStatus.QUEUED),
        (MessageStatus.SENDING, MessageStatus.SENT),
        (MessageStatus.SENDING, MessageStatus.FAILED),
        (MessageStatus.SENT, MessageStatus.DELIVERED),
        (MessageStatus.SENT, MessageStatus.UNDELIVERED),
        (MessageStatus.SENT, MessageStatus.FAILED),
    }
)

# Statuses a provider delivery report is allowed to move a message *to*.
_PROVIDER_TARGET_STATUSES = frozenset(
    {MessageStatus.DELIVERED, MessageStatus.UNDELIVERED, MessageStatus.FAILED}
)


@dataclass(frozen=True, slots=True)
class TransitionResult:
    applied: bool
    from_status: MessageStatus
    to_status: MessageStatus
    reason: str


@dataclass(eq=False, slots=True)
class Message:
    id: MessageId
    to: PhoneNumber
    from_number: PhoneNumber
    body: MessageBody | None  # None once purged by the 30-day retention job
    encoding: Encoding
    segment_count: int
    estimated_cost_usd: Decimal
    status: MessageStatus
    urgent: bool
    recipient_timezone: RecipientTimezone | None
    scheduled_at: datetime | None
    idempotency_key: IdempotencyKey
    request_fingerprint: str
    requester: str
    purpose: MessagePurpose
    provider_sid: str | None
    provider_error_code: str | None
    created_at: datetime
    updated_at: datetime
    sent_at: datetime | None
    finalized_at: datetime | None
    body_purged_at: datetime | None

    @classmethod
    def create(
        cls,
        *,
        id: MessageId,
        to: PhoneNumber,
        from_number: PhoneNumber,
        body: MessageBody,
        urgent: bool,
        recipient_timezone: RecipientTimezone | None,
        idempotency_key: IdempotencyKey,
        request_fingerprint: str,
        requester: str,
        price_per_segment_usd: Decimal,
        now: datetime,
        scheduled_at: datetime | None = None,
        purpose: MessagePurpose = MessagePurpose.TRANSACTIONAL,
    ) -> Message:
        """Create an accepted message: ``queued``, or ``held`` when ``scheduled_at`` is given."""
        segments = body.segments
        return cls(
            id=id,
            to=to,
            from_number=from_number,
            body=body,
            encoding=segments.encoding,
            segment_count=segments.segment_count,
            estimated_cost_usd=price_per_segment_usd * segments.segment_count,
            status=MessageStatus.HELD if scheduled_at is not None else MessageStatus.QUEUED,
            urgent=urgent,
            recipient_timezone=recipient_timezone,
            scheduled_at=scheduled_at,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            requester=requester,
            purpose=purpose,
            provider_sid=None,
            provider_error_code=None,
            created_at=now,
            updated_at=now,
            sent_at=None,
            finalized_at=None,
            body_purged_at=None,
        )

    def release(self, now: datetime) -> None:
        """held → queued: quiet-hours window opened."""
        self._transition(MessageStatus.QUEUED, now)

    def cancel(self, now: datetime) -> None:
        """held|queued → canceled: consent revoked before dispatch."""
        self._transition(MessageStatus.CANCELED, now)

    def mark_sending(self, now: datetime) -> None:
        """queued → sending. Must be committed *before* calling the provider (crash guard)."""
        self._transition(MessageStatus.SENDING, now)

    def touch(self, now: datetime) -> None:
        """Refresh updated_at without a state change — used by the sweeper so a re-enqueued
        stale message is not re-enqueued again on every sweep."""
        self.updated_at = now

    def requeue_for_retry(self, now: datetime) -> None:
        """sending → queued: the provider answered with a *transient* error, so the message
        goes back to the queue for a scheduled retry. Never used after a crash — a crashed
        dispatch leaves 'sending' untouched (see D-006)."""
        self._transition(MessageStatus.QUEUED, now)

    def mark_sent(self, provider_sid: str, now: datetime) -> None:
        """sending → sent. The SID is persisted in the same commit."""
        self._transition(MessageStatus.SENT, now)
        self.provider_sid = provider_sid
        self.sent_at = now

    def mark_failed(self, provider_error_code: str, now: datetime) -> None:
        """sending → failed: permanent provider error or retries exhausted."""
        self._transition(MessageStatus.FAILED, now)
        self.provider_error_code = provider_error_code

    def apply_provider_status(
        self,
        target: MessageStatus,
        now: datetime,
        *,
        provider_error_code: str | None = None,
    ) -> TransitionResult:
        """Apply a delivery-report status. Never raises: duplicates and out-of-order reports
        return ``applied=False`` with a reason, and the caller records the event."""
        current = self.status
        if target not in _PROVIDER_TARGET_STATUSES:
            return TransitionResult(False, current, target, "not_a_provider_target_status")
        if current == target:
            return TransitionResult(False, current, target, "duplicate")
        if (current, target) not in _ALLOWED_TRANSITIONS:
            reason = "retroactive" if current in TERMINAL_STATUSES else "invalid_transition"
            return TransitionResult(False, current, target, reason)
        self._apply(target, now)
        if provider_error_code is not None:
            self.provider_error_code = provider_error_code
        return TransitionResult(True, current, target, "applied")

    def _transition(self, target: MessageStatus, now: datetime) -> None:
        if (self.status, target) not in _ALLOWED_TRANSITIONS:
            raise InvalidStateTransitionError(
                f"Cannot transition from '{self.status}' to '{target}'",
                {"from": str(self.status), "to": str(target), "message_id": str(self.id)},
            )
        self._apply(target, now)

    def _apply(self, target: MessageStatus, now: datetime) -> None:
        self.status = target
        self.updated_at = now
        if target in TERMINAL_STATUSES:
            self.finalized_at = now
