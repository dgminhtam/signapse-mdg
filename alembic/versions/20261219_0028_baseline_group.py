"""Distinguish a seed group from observations that can follow it."""

from alembic import op

revision = "20261219_0028"
down_revision = "20261218_0027"


def upgrade() -> None:
    op.execute("ALTER TABLE monitor_stream ADD COLUMN baseline_ms bigint")


def downgrade() -> None:
    op.execute("ALTER TABLE monitor_stream DROP COLUMN baseline_ms")
