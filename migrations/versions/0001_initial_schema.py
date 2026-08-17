"""Initial schema: messages, consent_events, provider_status_events, inbound_messages.

Revision ID: 0001
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("to_number", sa.String(16), nullable=False),
        sa.Column("from_number", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("encoding", sa.String(5), nullable=False),
        sa.Column("segment_count", sa.Integer(), nullable=False),
        sa.Column("estimated_cost_usd", sa.Numeric(10, 5), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("urgent", sa.Boolean(), nullable=False),
        sa.Column("recipient_timezone", sa.String(64), nullable=True),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("requester", sa.String(64), nullable=False),
        sa.Column("provider_message_sid", sa.String(64), nullable=True),
        sa.Column("provider_error_code", sa.String(16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("body_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_messages_idempotency_key"),
    )
    op.create_index("ix_messages_status", "messages", ["status"])
    op.create_index("ix_messages_to_number", "messages", ["to_number"])
    op.create_index("ix_messages_created_at", "messages", ["created_at"])
    op.create_index("ix_messages_provider_sid", "messages", ["provider_message_sid"])

    op.create_table(
        "consent_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("phone_number", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("consent_text", sa.Text(), nullable=True),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_consent_events_phone",
        "consent_events",
        ["phone_number", "occurred_at", "created_at"],
    )

    op.create_table(
        "provider_status_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider_message_sid", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(16), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied", sa.Boolean(), nullable=False),
    )
    op.create_index(
        "ix_provider_status_events_sid", "provider_status_events", ["provider_message_sid"]
    )

    op.create_table(
        "inbound_messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider_sid", sa.String(64), nullable=False),
        sa.Column("from_number", sa.String(16), nullable=False),
        sa.Column("to_number", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("matched_keyword", sa.String(16), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("body_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("provider_sid", name="uq_inbound_messages_provider_sid"),
    )


def downgrade() -> None:
    op.drop_table("inbound_messages")
    op.drop_table("provider_status_events")
    op.drop_table("consent_events")
    op.drop_table("messages")
