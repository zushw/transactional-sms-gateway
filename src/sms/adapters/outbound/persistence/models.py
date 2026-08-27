"""ORM rows. The full schema is declared here so Alembic's metadata is complete (D-010), even
for tables whose repository landed later."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Index, Numeric, String, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class MessageRow(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_messages_idempotency_key"),
        Index("ix_messages_status", "status"),
        Index("ix_messages_to_number", "to_number"),
        Index("ix_messages_created_at", "created_at"),
        Index("ix_messages_provider_sid", "provider_message_sid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    to_number: Mapped[str] = mapped_column(String(16))
    from_number: Mapped[str] = mapped_column(String(16))
    body: Mapped[str | None] = mapped_column(Text)
    encoding: Mapped[str] = mapped_column(String(5))
    segment_count: Mapped[int] = mapped_column()
    estimated_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 5))
    status: Mapped[str] = mapped_column(String(12))
    urgent: Mapped[bool] = mapped_column()
    recipient_timezone: Mapped[str | None] = mapped_column(String(64))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    requester: Mapped[str] = mapped_column(String(64))
    # Why the message exists (migration 0005). Read by both consent checks, so it is a rule and
    # not a label; the server default keeps a path that forgets it under the gate, not outside.
    purpose: Mapped[str] = mapped_column(String(16), server_default="transactional")
    provider_message_sid: Mapped[str | None] = mapped_column(String(64))
    # 128 chars: AWS codes are "<ErrorCode>/<Reason>" pairs (up to ~66 chars).
    provider_error_code: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    body_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConsentEventRow(Base):
    __tablename__ = "consent_events"
    __table_args__ = (
        Index("ix_consent_events_phone", "phone_number", "occurred_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    phone_number: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(8))
    channel: Mapped[str] = mapped_column(String(32))
    consent_text: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Who consented, as opposed to which service reported it (migration 0004). All nullable:
    # keyword consent over SMS has no subject. 45 is the longest textual IPv6 address; the
    # user-agent is Text because truncating it would corrupt the evidence it exists to be.
    subject_ref: Mapped[str | None] = mapped_column(String(128))
    subject_ip: Mapped[str | None] = mapped_column(String(45))
    subject_user_agent: Mapped[str | None] = mapped_column(Text)


class ProviderStatusEventRow(Base):
    __tablename__ = "provider_status_events"
    __table_args__ = (Index("ix_provider_status_events_sid", "provider_message_sid"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    provider: Mapped[str | None] = mapped_column(String(16))
    provider_message_sid: Mapped[str] = mapped_column(String(64))
    # 32 chars: AWS statuses reach 19 ("CARRIER_UNREACHABLE"), Twilio's are short.
    status: Mapped[str] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied: Mapped[bool] = mapped_column()


class InboundMessageRow(Base):
    __tablename__ = "inbound_messages"
    __table_args__ = (UniqueConstraint("provider_sid", name="uq_inbound_messages_provider_sid"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    provider: Mapped[str | None] = mapped_column(String(16))
    provider_sid: Mapped[str] = mapped_column(String(64))
    from_number: Mapped[str] = mapped_column(String(16))
    to_number: Mapped[str] = mapped_column(String(16))
    body: Mapped[str | None] = mapped_column(Text)
    matched_keyword: Mapped[str | None] = mapped_column(String(16))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    body_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
