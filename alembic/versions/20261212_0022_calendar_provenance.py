"""Retain publisher notices and first MDG observation, without backfilling history."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261212_0022"
down_revision = "20261105_0021"


def upgrade() -> None:
    op.add_column("economic_calendar_events", sa.Column("provenance", JSONB()))
    op.add_column(
        "economic_calendar_events", sa.Column("first_actual_seen_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("economic_calendar_events", "first_actual_seen_at")
    op.drop_column("economic_calendar_events", "provenance")
