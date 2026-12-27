"""Persist calendar sync evidence independently of event timestamps."""

import sqlalchemy as sa

from alembic import op

revision = "20261227_0025"
down_revision = "20261214_0024"


def upgrade() -> None:
    # No historical sync can be certified by inspecting the events alone.
    op.create_table(
        "economic_calendar_coverage",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True)),
        sa.Column("window_end", sa.DateTime(timezone=True)),
        sa.Column("last_successful_sync_at", sa.DateTime(timezone=True)),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_attempt_status", sa.Text(), nullable=False),
        sa.Column("as_of_cursor", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("economic_calendar_coverage")
