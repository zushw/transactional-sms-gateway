"""SQLAlchemy implementations of the persistence ports.

Repositories operate inside a session owned by the UnitOfWork; they never commit.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from sms.adapters.outbound.persistence.mappers import (
    consent_event_to_row,
    copy_message_to_row,
    inbound_to_row,
    message_to_row,
    provider_event_to_row,
    row_to_message,
)
from sms.adapters.outbound.persistence.models import (
    ConsentEventRow,
    InboundMessageRow,
    MessageRow,
)
from sms.domain.model.consent import (
    ConsentChannel,
    ConsentEvent,
    ConsentKind,
    ConsentStatus,
    ConsentTrailEntry,
)
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.inbound import InboundMessage
from sms.domain.model.message import Message, MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderStatusEvent


class PostgresMessageRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, message: Message) -> None:
        self._session.add(message_to_row(message))

    def get(self, message_id: MessageId) -> Message | None:
        row = self._session.get(MessageRow, message_id.value)
        return row_to_message(row) if row is not None else None

    def get_by_idempotency_key(self, key: IdempotencyKey) -> Message | None:
        stmt = select(MessageRow).where(MessageRow.idempotency_key == key.value)
        row = self._session.scalars(stmt).one_or_none()
        return row_to_message(row) if row is not None else None

    def get_by_provider_sid(self, provider_sid: str) -> Message | None:
        stmt = select(MessageRow).where(MessageRow.provider_message_sid == provider_sid)
        row = self._session.scalars(stmt).one_or_none()
        return row_to_message(row) if row is not None else None

    def save(self, message: Message) -> None:
        row = self._session.get(MessageRow, message.id.value)
        if row is None:
            raise LookupError(f"Message {message.id} was never added; use add() first")
        copy_message_to_row(message, row)

    def list_held_due(self, now: datetime, limit: int) -> list[Message]:
        stmt = (
            select(MessageRow)
            .where(
                MessageRow.status == MessageStatus.HELD.value,
                MessageRow.scheduled_at <= now,
            )
            .order_by(MessageRow.scheduled_at)
            .limit(limit)
        )
        return [row_to_message(row) for row in self._session.scalars(stmt)]

    def list_stuck_sending(self, older_than: datetime, limit: int) -> list[Message]:
        stmt = (
            select(MessageRow)
            .where(
                MessageRow.status == MessageStatus.SENDING.value,
                MessageRow.updated_at < older_than,
            )
            .order_by(MessageRow.updated_at)
            .limit(limit)
        )
        return [row_to_message(row) for row in self._session.scalars(stmt)]

    def list_queued_stale(self, older_than: datetime, limit: int) -> list[Message]:
        stmt = (
            select(MessageRow)
            .where(
                MessageRow.status == MessageStatus.QUEUED.value,
                MessageRow.updated_at < older_than,
            )
            .order_by(MessageRow.updated_at)
            .limit(limit)
        )
        return [row_to_message(row) for row in self._session.scalars(stmt)]

    def list_pending_for(self, phone: PhoneNumber, limit: int) -> list[Message]:
        stmt = (
            select(MessageRow)
            .where(
                MessageRow.to_number == phone.value,
                MessageRow.status.in_([MessageStatus.HELD.value, MessageStatus.QUEUED.value]),
            )
            .order_by(MessageRow.created_at)
            .limit(limit)
        )
        return [row_to_message(row) for row in self._session.scalars(stmt)]

    def purge_bodies_older_than(self, cutoff: datetime, purged_at: datetime) -> int:
        stmt = (
            update(MessageRow)
            .where(MessageRow.created_at < cutoff, MessageRow.body.is_not(None))
            .values(body=None, body_purged_at=purged_at)
        )
        return _rowcount(self._session.execute(stmt))


class PostgresConsentRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def append(self, event: ConsentEvent) -> None:
        # created_at is the infrastructure write-stamp (row insertion time), distinct from the
        # domain-level occurred_at carried by the event — hence not injected via Clock.
        self._session.add(consent_event_to_row(event, created_at=datetime.now(UTC)))

    def current_status(self, phone: PhoneNumber) -> ConsentStatus:
        stmt = (
            select(ConsentEventRow.kind)
            .where(ConsentEventRow.phone_number == phone.value)
            .order_by(ConsentEventRow.occurred_at.desc(), ConsentEventRow.created_at.desc())
            .limit(1)
        )
        kind = self._session.scalars(stmt).one_or_none()
        if kind is None:
            return ConsentStatus.NONE
        return ConsentStatus(kind)

    def trail(self, phone: PhoneNumber, limit: int) -> list[ConsentTrailEntry]:
        # Four columns, not the row: the consent text and the three subject columns are never
        # loaded, so nothing downstream can leak them and no write invariant is re-checked on a
        # read (D-031 — reading consent answers 200 with `none`, and the trail carries metadata
        # only).
        stmt = (
            select(
                ConsentEventRow.kind,
                ConsentEventRow.channel,
                ConsentEventRow.actor,
                ConsentEventRow.occurred_at,
            )
            .where(ConsentEventRow.phone_number == phone.value)
            .order_by(ConsentEventRow.occurred_at.desc(), ConsentEventRow.created_at.desc())
            .limit(limit)
        )
        return [
            ConsentTrailEntry(
                kind=ConsentKind(kind),
                channel=ConsentChannel(channel),
                actor=actor,
                occurred_at=occurred_at,
            )
            for kind, channel, actor, occurred_at in self._session.execute(stmt)
        ]


class PostgresProviderEventRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, event: ProviderStatusEvent) -> None:
        self._session.add(provider_event_to_row(event))


class PostgresInboundRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add_if_absent(self, inbound: InboundMessage) -> bool:
        row = inbound_to_row(inbound)
        stmt = (
            pg_insert(InboundMessageRow)
            .values(
                id=row.id,
                provider_sid=row.provider_sid,
                from_number=row.from_number,
                to_number=row.to_number,
                body=row.body,
                matched_keyword=row.matched_keyword,
                received_at=row.received_at,
                processed_at=row.processed_at,
                body_purged_at=row.body_purged_at,
            )
            .on_conflict_do_nothing(constraint="uq_inbound_messages_provider_sid")
            # RETURNING yields the row only when it was actually inserted; psycopg's rowcount
            # is unreliable (-1) for INSERT .. ON CONFLICT here.
            .returning(InboundMessageRow.id)
        )
        inserted_id = self._session.execute(stmt).scalar_one_or_none()
        return inserted_id is not None

    def purge_bodies_older_than(self, cutoff: datetime, purged_at: datetime) -> int:
        stmt = (
            update(InboundMessageRow)
            .where(InboundMessageRow.received_at < cutoff, InboundMessageRow.body.is_not(None))
            .values(body=None, body_purged_at=purged_at)
        )
        return _rowcount(self._session.execute(stmt))


def _rowcount(result: object) -> int:
    """DML executions return CursorResult at runtime, but Session.execute is typed as
    Result (which has no rowcount) — narrow explicitly."""
    return cast("CursorResult[object]", result).rowcount
