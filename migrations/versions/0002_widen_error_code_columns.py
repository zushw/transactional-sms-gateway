"""Widen provider error-code columns to fit internal codes ('retries_exhausted',
'reconciliation_required'), which exceed the original varchar(16).

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "messages",
        "provider_error_code",
        type_=sa.String(32),
        existing_type=sa.String(16),
        existing_nullable=True,
    )
    op.alter_column(
        "provider_status_events",
        "error_code",
        type_=sa.String(32),
        existing_type=sa.String(16),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Narrowing fails if any stored code is longer than 16 chars — that is intentional:
    # better an explicit failure than silent truncation of diagnostic data.
    op.alter_column(
        "provider_status_events",
        "error_code",
        type_=sa.String(16),
        existing_type=sa.String(32),
        existing_nullable=True,
    )
    op.alter_column(
        "messages",
        "provider_error_code",
        type_=sa.String(16),
        existing_type=sa.String(32),
        existing_nullable=True,
    )
