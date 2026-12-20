"""Native completed candle change log, separate from v1 cached candles."""

from alembic import op

revision = "20261218_0026"
down_revision = "20261218_0025"


def upgrade() -> None:
    op.execute("""CREATE TABLE monitor_bar (
        generation bigint NOT NULL, frame text NOT NULL, change_seq bigint NOT NULL,
        opened timestamptz NOT NULL, end_exclusive timestamptz NOT NULL,
        revision bigint NOT NULL, prices jsonb NOT NULL,
        fetched_at timestamptz NOT NULL,
        available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (generation,frame,change_seq),
        UNIQUE (generation,frame,opened,revision)
    )""")


def downgrade() -> None:
    op.execute("DROP TABLE monitor_bar")
