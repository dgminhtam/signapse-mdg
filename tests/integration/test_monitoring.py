import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.monitoring import DAY, Journal
from app.domain.monitoring import Gap, Tick
from app.domain.mt5_time import to_broker_wall
from app.domain.symbols import SupportedSymbol
from app.providers.mt5 import PROVIDER, MT5Provider

TRACE = json.loads(Path("docs/fixtures/monitoring-v1.json").read_text())
NOW = datetime(2026, 12, 19, tzinfo=UTC)


async def test_commit_and_recovery(database_engine, tmp_path):
    factory = async_sessionmaker(database_engine)
    journal = Journal(factory)
    pages = [
        [Tick.model_validate(t).model_copy(update={"ms": t["ms"] - 7 * DAY}) for t in p]
        for p in TRACE["pages"]
    ]
    async with factory.begin() as db:
        await db.execute(text("ALTER TABLE monitor_stream ADD CONSTRAINT fail CHECK (head<3)"))
    with pytest.raises(IntegrityError):
        await journal.ingest(1, pages[0], True, pages[0][-1].ms, NOW)
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM monitor_tick")) == 0
        assert await db.scalar(text("SELECT head FROM monitor_stream")) == 0
        await db.execute(text("ALTER TABLE monitor_stream DROP CONSTRAINT fail"))
    for page, head in zip(pages, TRACE["heads"], strict=True):
        assert await journal.ingest(1, page, True, page[-1].ms, NOW) == head
    bad = pages[-1].copy()
    bad[0] = bad[0].model_copy(update={"bid": "98"})
    with pytest.raises(Gap, match="CONFLICT"):
        await journal.ingest(1, bad, True, bad[-1].ms, NOW)
    last = pages[-1][-1]
    midnight = last.model_copy(update={"ms": (last.ms // DAY + 1) * DAY})
    assert await journal.ingest(1, [last, midnight], True, midnight.ms, NOW) == 6
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT count(distinct tableoid) FROM monitor_tick")) == 2
        assert await db.scalar(text("SELECT count(*) FROM monitor_gap")) == 1
        await db.execute(text("UPDATE monitor_stream SET interested=true"))
    token = tmp_path / "token"
    token.write_text("a" * 64)
    symbol = SupportedSymbol("XAU/USD", "COMMODITY", PROVIDER, "XAUUSD", True, 2)
    provider = MT5Provider([symbol], token_file=token, host="127.0.0.1", port=0, journal=journal)
    await provider.start()
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", provider._server.sockets[0].getsockname()[1]
        )
        now = datetime.now(UTC)
        hello = dict(
            type="hello",
            version=1,
            server=TRACE["server"],
            monitoring=1,
            mode="REAL",
            basis="BID",
            service=True,
            algoTrading=False,
            symbols=["XAUUSD"],
            serverTime=int(to_broker_wall(now).timestamp()),
            utcTime=int(now.timestamp()),
        )
        writer.write(("HELLO " + "a" * 64 + "\n" + json.dumps(hello) + "\n").encode())
        request = (await asyncio.wait_for(reader.readline(), 5)).decode().strip().split("\t")
        assert request[2:] == ["1", str(midnight.ms), "0"]
        # Use an historical, already committed group for an inclusive resend.
        reply = dict(
            type="ticks",
            id=request[1],
            generation=1,
            seq=1,
            complete=True,
            until=midnight.ms,
            ticks=[midnight.model_dump()],
        )
        writer.write((json.dumps(reply) + "\n").encode())
        ack = (await asyncio.wait_for(reader.readline(), 5)).decode().strip().split("\t")
        assert ack == ["ACK", request[1], str(midnight.ms), "0"]
        async with factory() as db:
            assert await db.scalar(text("SELECT head FROM monitor_stream")) == 6
        assert await journal.expire(datetime(2027, 1, 1, tzinfo=UTC)) == 5
        async with factory() as db:
            assert await db.scalar(text("SELECT first_seq FROM monitor_stream")) == 6
            assert await db.scalar(text("SELECT count(*) FROM monitor_tick")) == 1
        writer.close()
        await writer.wait_closed()
    finally:
        await provider.close()
