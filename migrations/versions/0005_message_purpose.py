"""Record why a message exists, because two consent checks now read it.

``purpose`` tells a verification from an ordinary transactional send. Both consent checks — the
one in the accept path and the worker's re-check before the provider call — read this column, so
it is not a reporting label: a verification whose purpose did not survive the round trip would be
accepted at the door and cancelled by the worker for missing consent, seconds later, with the
caller already told 202.

Backfilled to 'transactional', which is what every row that exists when this runs is. The default
stays on the column afterwards for the same reason the domain defaults that way: a path that
forgets to set a purpose must land *under* the consent gate, never outside it.

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column(
            "purpose",
            sa.String(16),
            nullable=False,
            server_default="transactional",
        ),
    )


def downgrade() -> None:
    # Dropping this loses the distinction between a verification and an ordinary send for rows
    # already written. The trade is the same one 0004 made: a downgrade that cannot run is not a
    # downgrade. What survives is the message itself; what is lost is why it was sent, which
    # nothing outside the consent checks reads.
    op.drop_column("messages", "purpose")
