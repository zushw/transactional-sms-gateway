"""Record who consented, alongside which service reported it.

Three additive, nullable columns on ``consent_events``. ``actor`` holds the calling service's
name, so it answers "who reported this" and never "who agreed"; a caller that keeps no
consent table of its own leaves this trail as the only place that answer can live.

Sizes, and why each one:
- ``subject_ref`` String(128) — an opaque identifier in the caller's own namespace ("user:42").
  128 leaves room for a UUID-shaped one without inviting a payload.
- ``subject_ip`` String(45) — the maximum length of a textual IPv6 address, including an
  IPv4-mapped form like "::ffff:192.168.1.1".
- ``subject_user_agent`` Text — user-agent strings have no upper bound worth guessing, and a
  truncated one is corrupted evidence in the contestation this column exists to answer. The
  length limit lives at the HTTP edge, where a caller can be told it sent too much.

Nullable is not laziness: consent granted by keyword (a START over SMS) has no subject at all,
and neither does a revocation appended by the provider-block path (D-025 — a permanent opt-out
error from the provider records the revocation in the trail).

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("consent_events", sa.Column("subject_ref", sa.String(128), nullable=True))
    op.add_column("consent_events", sa.Column("subject_ip", sa.String(45), nullable=True))
    op.add_column("consent_events", sa.Column("subject_user_agent", sa.Text(), nullable=True))


def downgrade() -> None:
    # Unlike 0002 and 0003, this one cannot refuse to run when data would be lost: dropping a
    # column is the only way back, and a downgrade that becomes impossible after the first
    # consent is not a downgrade. The loss is real and one-way — what survives is the core of
    # the trail (number, text, actor, timestamp), which is what the consent gate reads.
    op.drop_column("consent_events", "subject_user_agent")
    op.drop_column("consent_events", "subject_ip")
    op.drop_column("consent_events", "subject_ref")
