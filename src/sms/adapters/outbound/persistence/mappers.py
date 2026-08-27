"""Explicit mapping between domain entities and ORM rows."""

from __future__ import annotations

from datetime import datetime

from sms.adapters.outbound.persistence.models import (
    ConsentEventRow,
    InboundMessageRow,
    MessageRow,
    ProviderStatusEventRow,
)
from sms.domain.model.body import Encoding, MessageBody
from sms.domain.model.consent import ConsentChannel, ConsentEvent, ConsentKind
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.inbound import InboundMessage
from sms.domain.model.message import Message, MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderStatusEvent
from sms.domain.model.quiet_hours import RecipientTimezone


def message_to_row(message: Message) -> MessageRow:
    return MessageRow(
        id=message.id.value,
        to_number=message.to.value,
        from_number=message.from_number.value,
        body=message.body.value if message.body is not None else None,
        encoding=message.encoding.value,
        segment_count=message.segment_count,
        estimated_cost_usd=message.estimated_cost_usd,
        status=message.status.value,
        urgent=message.urgent,
        recipient_timezone=(
            message.recipient_timezone.value if message.recipient_timezone is not None else None
        ),
        scheduled_at=message.scheduled_at,
        idempotency_key=message.idempotency_key.value,
        request_fingerprint=message.request_fingerprint,
        requester=message.requester,
        provider_message_sid=message.provider_sid,
        provider_error_code=message.provider_error_code,
        created_at=message.created_at,
        updated_at=message.updated_at,
        sent_at=message.sent_at,
        finalized_at=message.finalized_at,
        body_purged_at=message.body_purged_at,
    )


def row_to_message(row: MessageRow) -> Message:
    return Message(
        id=MessageId(row.id),
        to=PhoneNumber(row.to_number),
        from_number=PhoneNumber(row.from_number),
        body=MessageBody(row.body) if row.body is not None else None,
        encoding=Encoding(row.encoding),
        segment_count=row.segment_count,
        estimated_cost_usd=row.estimated_cost_usd,
        status=MessageStatus(row.status),
        urgent=row.urgent,
        recipient_timezone=(
            RecipientTimezone(row.recipient_timezone)
            if row.recipient_timezone is not None
            else None
        ),
        scheduled_at=row.scheduled_at,
        idempotency_key=IdempotencyKey(row.idempotency_key),
        request_fingerprint=row.request_fingerprint,
        requester=row.requester,
        provider_sid=row.provider_message_sid,
        provider_error_code=row.provider_error_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
        sent_at=row.sent_at,
        finalized_at=row.finalized_at,
        body_purged_at=row.body_purged_at,
    )


def copy_message_to_row(message: Message, row: MessageRow) -> None:
    """Apply entity mutations onto an existing tracked row (UPDATE path)."""
    row.body = message.body.value if message.body is not None else None
    row.status = message.status.value
    row.scheduled_at = message.scheduled_at
    row.provider_message_sid = message.provider_sid
    row.provider_error_code = message.provider_error_code
    row.updated_at = message.updated_at
    row.sent_at = message.sent_at
    row.finalized_at = message.finalized_at
    row.body_purged_at = message.body_purged_at


def consent_event_to_row(event: ConsentEvent, created_at: datetime) -> ConsentEventRow:
    return ConsentEventRow(
        id=event.id,
        phone_number=event.phone_number.value,
        kind=event.kind.value,
        channel=event.channel.value,
        consent_text=event.consent_text,
        actor=event.actor,
        occurred_at=event.occurred_at,
        created_at=created_at,
        subject_ref=event.subject_ref,
        subject_ip=event.subject_ip,
        subject_user_agent=event.subject_user_agent,
    )


def row_to_consent_event(row: ConsentEventRow) -> ConsentEvent:
    """The read side of the trail. ``created_at`` is not carried back: it is the infrastructure
    write-stamp, not part of the domain event, and the trail is ordered by ``occurred_at`` with
    it only as a tie-break."""
    return ConsentEvent(
        id=row.id,
        phone_number=PhoneNumber(row.phone_number),
        kind=ConsentKind(row.kind),
        channel=ConsentChannel(row.channel),
        consent_text=row.consent_text,
        actor=row.actor,
        occurred_at=row.occurred_at,
        subject_ref=row.subject_ref,
        subject_ip=row.subject_ip,
        subject_user_agent=row.subject_user_agent,
    )


def provider_event_to_row(event: ProviderStatusEvent) -> ProviderStatusEventRow:
    return ProviderStatusEventRow(
        id=event.id,
        provider=event.provider,
        provider_message_sid=event.provider_message_sid,
        status=event.status,
        error_code=event.error_code,
        payload=dict(event.payload),
        received_at=event.received_at,
        applied=event.applied,
    )


def inbound_to_row(inbound: InboundMessage) -> InboundMessageRow:
    return InboundMessageRow(
        id=inbound.id,
        provider=inbound.provider,
        provider_sid=inbound.provider_sid,
        from_number=inbound.from_number.value,
        to_number=inbound.to_number.value,
        body=inbound.body,
        matched_keyword=(
            inbound.matched_keyword.value if inbound.matched_keyword is not None else None
        ),
        received_at=inbound.received_at,
        processed_at=inbound.processed_at,
        body_purged_at=inbound.body_purged_at,
    )
