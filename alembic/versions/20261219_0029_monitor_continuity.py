"""Fence aggregate subscription and locate durable discontinuities on replay."""

from alembic import op

revision = "20261219_0029"
down_revision = "20261219_0028"


def upgrade() -> None:
    op.execute("ALTER TABLE monitor_stream ADD COLUMN owner_epoch bigint NOT NULL DEFAULT 0")
    op.execute("CREATE INDEX monitor_gap_edge ON monitor_gap(generation,after_seq,detected_at)")
    # P1 did not persist offline transport gaps. Existing history remains audit-only.
    op.execute("ALTER TABLE monitor_stream ADD COLUMN legacy_head bigint NOT NULL DEFAULT 0")
    op.execute("UPDATE monitor_stream SET legacy_head=head")


def downgrade() -> None:
    op.execute("ALTER TABLE monitor_stream DROP COLUMN owner_epoch, DROP COLUMN legacy_head")
    op.execute("DROP INDEX monitor_gap_edge")
