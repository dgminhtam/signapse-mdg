"""BTCUSDT Spot LAST journal. Exchange trade IDs are distinct from replay sequence."""

from alembic import op

revision = "20261219_0030"
down_revision = "20261219_0029"


def upgrade() -> None:
    op.execute("""CREATE TABLE btc_stream (
        generation bigint PRIMARY KEY, head bigint NOT NULL DEFAULT 0,
        first_seq bigint NOT NULL DEFAULT 1, trade_id bigint, gap text,
        interested boolean NOT NULL DEFAULT false, interest_revision bigint NOT NULL DEFAULT 0,
        owner_epoch bigint NOT NULL DEFAULT 0, checked_at timestamptz
    )""")
    op.execute("INSERT INTO btc_stream(generation) VALUES(1)")
    op.execute("""CREATE TABLE btc_trade (
        generation bigint NOT NULL, seq bigint NOT NULL, trade_id bigint NOT NULL,
        payload jsonb NOT NULL, received_at timestamptz NOT NULL,
        available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(generation,seq), UNIQUE(generation,trade_id)
    )""")
    op.execute("""CREATE TABLE btc_gap (
        generation bigint NOT NULL, after_seq bigint NOT NULL, reason text NOT NULL,
        detected_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )""")
    op.execute("CREATE TABLE btc_bar (LIKE monitor_bar INCLUDING ALL)")


def downgrade() -> None:
    op.execute("DROP TABLE btc_bar,btc_gap,btc_trade,btc_stream")
