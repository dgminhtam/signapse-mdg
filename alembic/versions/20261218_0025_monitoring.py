"""Durable XAU monitoring cursor and partitioned observations."""

from alembic import op

revision = "20261218_0025"
down_revision = "20261214_0024"


def upgrade() -> None:
    op.execute("""CREATE TABLE monitor_stream (
        generation bigint PRIMARY KEY, head bigint NOT NULL DEFAULT 0,
        anchor jsonb NOT NULL DEFAULT '[]', gap text, checked_at timestamptz,
        interested boolean NOT NULL DEFAULT false, interest_revision bigint NOT NULL DEFAULT 0,
        first_seq bigint NOT NULL DEFAULT 1, partition_day bigint
    )""")
    op.execute("INSERT INTO monitor_stream(generation) VALUES (1)")
    op.execute("""CREATE TABLE monitor_tick (
        generation bigint NOT NULL, seq bigint NOT NULL, ms bigint NOT NULL,
        ordinal int NOT NULL, payload jsonb NOT NULL, event_time timestamptz NOT NULL,
        received_at timestamptz NOT NULL,
        available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (generation,ms,ordinal)
    ) PARTITION BY RANGE (ms)""")
    op.execute("CREATE INDEX monitor_replay ON monitor_tick(generation,seq)")
    op.execute("""CREATE TABLE monitor_gap (
        generation bigint NOT NULL, after_seq bigint NOT NULL, reason text NOT NULL,
        detected_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")


def downgrade() -> None:
    op.execute("DROP TABLE monitor_gap,monitor_tick,monitor_stream")
