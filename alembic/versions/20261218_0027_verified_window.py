"""Persist the last audited sequence for each generation."""

from alembic import op

revision = "20261218_0027"
down_revision = "20261218_0026"


def upgrade() -> None:
    op.execute("ALTER TABLE monitor_stream ADD COLUMN audited_seq bigint NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE monitor_stream DROP COLUMN audited_seq")
