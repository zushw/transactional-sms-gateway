"""Make the provider-facing columns able to hold AWS End User Messaging data.

Three changes, all additive:
- ``provider`` on the two tables fed by provider callbacks, so a mixed stream (Twilio in
  flight + AWS) stays auditable during the cutover window. Backfilled to 'twilio': every row
  that exists when this runs came from Twilio.
- ``provider_status_events.status`` widened to 32: AWS statuses reach 19 characters
  ("CARRIER_UNREACHABLE") against Twilio's 11.
- error-code columns widened to 128: AWS has no numeric code, so the diagnostic we persist is
  "<ErrorCode>/<Reason>" (e.g. "ServiceQuotaExceededException/MONTHLY_SPEND_LIMIT_REACHED_FOR_TEXT",
  66 characters).

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("provider_status_events", sa.Column("provider", sa.String(16), nullable=True))
    op.add_column("inbound_messages", sa.Column("provider", sa.String(16), nullable=True))
    op.execute("UPDATE provider_status_events SET provider = 'twilio' WHERE provider IS NULL")
    op.execute("UPDATE inbound_messages SET provider = 'twilio' WHERE provider IS NULL")

    op.alter_column(
        "provider_status_events",
        "status",
        type_=sa.String(32),
        existing_type=sa.String(16),
        existing_nullable=False,
    )
    op.alter_column(
        "provider_status_events",
        "error_code",
        type_=sa.String(128),
        existing_type=sa.String(32),
        existing_nullable=True,
    )
    op.alter_column(
        "messages",
        "provider_error_code",
        type_=sa.String(128),
        existing_type=sa.String(32),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Same rule as 0002: narrowing fails loudly if any stored value no longer fits, because
    # silent truncation of diagnostic data is worse than a failed downgrade.
    op.alter_column(
        "messages",
        "provider_error_code",
        type_=sa.String(32),
        existing_type=sa.String(128),
        existing_nullable=True,
    )
    op.alter_column(
        "provider_status_events",
        "error_code",
        type_=sa.String(32),
        existing_type=sa.String(128),
        existing_nullable=True,
    )
    op.alter_column(
        "provider_status_events",
        "status",
        type_=sa.String(16),
        existing_type=sa.String(32),
        existing_nullable=False,
    )
    op.drop_column("inbound_messages", "provider")
    op.drop_column("provider_status_events", "provider")
