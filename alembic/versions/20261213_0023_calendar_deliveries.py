"""Durable receipt and notification records. No webhook payloads or secrets."""

import sqlalchemy as sa

from alembic import op

revision = "20261213_0023"
down_revision = "20261212_0022"


def upgrade() -> None:
    op.create_table(
        "calendar_deliveries",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("fingerprint", sa.Text(), unique=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("refreshed_at", sa.DateTime(timezone=True)),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_calendar_pending",
        "calendar_deliveries",
        ["received_at"],
        postgresql_where=sa.text("delivered_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("calendar_deliveries")
