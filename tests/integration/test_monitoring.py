import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.routes_monitoring import read_page
from app.core.config import get_settings
from app.db.monitor_bars import append_bars
from app.db.monitoring import DAY, Journal
from app.domain.candles import Candle
from app.domain.monitoring import Gap, Tick
from app.domain.mt5_time import to_broker_wall
from app.domain.symbols import SupportedSymbol
from app.main import create_app
from app.providers.mt5 import PROVIDER, MT5Provider

TRACE = json.loads(Path("docs/fixtures/monitoring-v1.json").read_text())
NOW = datetime(2026, 12, 19, tzinfo=UTC)


async def test_commit_and_recovery(database_engine, tmp_path, monkeypatch):
    factory = async_sessionmaker(database_engine)
    journal = Journal(factory)
    # Keep historical event times, but receive this replay inside the live 24 h retention window.
    received = datetime.now(UTC)
    pages = [
        [Tick.model_validate(t).model_copy(update={"ms": t["ms"] - 7 * DAY}) for t in p]
        for p in TRACE["pages"]
    ]
    async with factory.begin() as db:
        await db.execute(text("ALTER TABLE monitor_stream ADD CONSTRAINT fail CHECK (head<3)"))
    with pytest.raises(IntegrityError):
        await journal.ingest(1, pages[0], True, pages[0][-1].ms, received)
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM monitor_tick")) == 0
        assert await db.scalar(text("SELECT head FROM monitor_stream")) == 0
        await db.execute(text("ALTER TABLE monitor_stream DROP CONSTRAINT fail"))
    for page, head in zip(pages, TRACE["heads"], strict=True):
        assert await journal.ingest(1, page, True, page[-1].ms, received) == head
    last = pages[-1][-1]
    midnight = last.model_copy(update={"ms": (last.ms // DAY + 1) * DAY})
    assert await journal.ingest(1, [last, midnight], True, midnight.ms, received) == 6
    async with factory.begin() as db:
        assert await db.scalar(text("SELECT count(distinct tableoid) FROM monitor_tick")) == 2
        assert await db.scalar(text("SELECT count(*) FROM monitor_gap")) == 0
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
            probe=True,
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
        assert request[0] == "PROBE"
        expected = await journal.audit_window(1)
        writer.write(
            (
                json.dumps(
                    dict(
                        type="ticks",
                        id=request[1],
                        generation=1,
                        seq=1,
                        complete=True,
                        until=midnight.ms,
                        ticks=[t.model_dump() for t in expected],
                    )
                )
                + "\n"
            ).encode()
        )
        request = (await asyncio.wait_for(reader.readline(), 5)).decode().strip().split("\t")
        assert request[0] == "TICKS"
        assert request[2:] == ["1", str(midnight.ms), "0"]
        # Use an historical, already committed group for an inclusive resend.
        reply = dict(
            type="ticks",
            id=request[1],
            generation=1,
            seq=2,
            complete=True,
            until=midnight.ms,
            ticks=[midnight.model_dump()],
        )
        writer.write((json.dumps(reply) + "\n").encode())
        ack = (await asyncio.wait_for(reader.readline(), 5)).decode().strip().split("\t")
        assert ack == ["ACK", request[1], str(midnight.ms), "0"]
        async with factory() as db:
            assert await db.scalar(text("SELECT head FROM monitor_stream")) == 6
        monkeypatch.setenv("MONITORING_TOKEN", "x" * 40)
        get_settings.cache_clear()
        async with AsyncClient(
            transport=ASGITransport(app=create_app()), base_url="http://test/v1/monitoring/"
        ) as http:
            assert (await http.get("head")).status_code == 403
            http.headers["Authorization"] = "Bearer " + "x" * 40
            state = (await http.get("head")).json()
            assert state["head"] == 6 and state["gap"] == "STALE"
            assert (
                await http.put("interest?generation=1&ownerEpoch=1&revision=0&enabled=true")
            ).status_code == 200
            assert (
                await http.put("interest?generation=1&ownerEpoch=1&revision=0&enabled=false")
            ).status_code == 409
            opened = NOW - timedelta(hours=1)
            bar = Candle(
                "XAU/USD",
                "COMMODITY",
                PROVIDER,
                "XAUUSD",
                "15m",
                opened,
                opened + timedelta(minutes=15, milliseconds=-1),
                Decimal(100),
                Decimal(105),
                Decimal(99),
                Decimal(104),
                Decimal(0),
                True,
            )
            async with factory.begin() as db:
                assert await append_bars(db, 1, "15m", [bar], NOW) == 1
                assert (
                    await append_bars(db, 1, "15m", [replace(bar, close=Decimal("104.00"))], NOW)
                    == 1
                )
                assert await append_bars(db, 1, "15m", [replace(bar, complete=False)], NOW) == 1
                assert (await http.get("head")).json()["candleHeads"] == {}
            assert (await http.get("head")).json()["candleHeads"] == {"15m": 1}
            async with factory.begin() as db:
                assert await append_bars(db, 1, "15m", [replace(bar, close=Decimal(100))], NOW) == 2
            path = "candles?generation=1&frame=15m&after=0&head="
            versions = (await http.get(path + "2")).json()
            assert [(v["revision"], v["close"]) for v in versions] == [(1, "104"), (2, "100")]
            assert (await http.get(path + "3")).status_code == 409
            replay = (await http.get("replay?generation=1&head=5&after=2&limit=2")).json()
            assert [t["seq"] for t in replay["events"]] == [3, 4]
            assert replay["head"] == 5
            assert (await http.get("replay?generation=2&head=5&after=2")).json()[
                "gap"
            ] == "GENERATION"
        assert await journal.expire(received + timedelta(hours=25)) == 5
        async with factory() as db:
            assert await db.scalar(text("SELECT first_seq FROM monitor_stream")) == 6
            assert await db.scalar(text("SELECT count(*) FROM monitor_tick")) == 1
        writer.close()
        await writer.wait_closed()
    finally:
        await provider.close()


async def test_late_ticks_are_not_acknowledged_or_silently_rewritten(
    database_engine, tmp_path, monkeypatch
):
    factory = async_sessionmaker(database_engine)
    journal = Journal(factory)
    token = tmp_path / "token"
    token.write_text("x" * 64)
    symbol = SupportedSymbol("XAU/USD", "COMMODITY", PROVIDER, "XAUUSD", True, 2)
    provider = MT5Provider([symbol], token_file=token, host="127.0.0.1", port=0, journal=journal)
    async with factory.begin() as db:
        await db.execute(text("UPDATE monitor_stream SET interested=true"))
    now = int(to_broker_wall(datetime.now(UTC)).timestamp() * 1000) - 2000
    rows = [
        Tick(ms=now + delta, ordinal=0, bid="99", ask="100", flags=flags)
        for delta, flags in zip(
            [0, 209, 273, 348, 409, 458, 521, 594, 669, 744],
            [1030, 1030, 1030, 1030, 1028, 1026, 1030, 1030, 1028, 1030],
            strict=True,
        )
    ]
    rows.append(rows[-1].model_copy(update={"ordinal": 1, "bid": "101", "ask": "102"}))
    samples = iter([rows[:1], [rows[0], *rows[-2:]], rows, rows])
    calls = []

    async def probe(writer, generation, start, end):
        calls.append((start, end))
        if len(calls) == 4:
            async with factory() as db:
                assert (
                    await db.execute(text("SELECT head,gap,audited_seq FROM monitor_stream"))
                ).one() == (0, "WARM_UP", 0)
                assert await db.scalar(text("SELECT count(*) FROM monitor_tick")) == 0
        return next(samples)

    async def instant(seconds):
        pass

    monkeypatch.setattr(provider, "_probe", probe)
    with monkeypatch.context() as mp:
        mp.setattr(asyncio, "sleep", instant)
        await provider._warm_up(None, journal, 1, 0)
    assert calls[2] == calls[3] == (now, now + 744)
    async with factory() as db:
        assert (
            await db.execute(text("SELECT head,gap,audited_seq FROM monitor_stream"))
        ).one() == (2, None, 2)
    assert await journal.audit_window(1) == rows[-2:]
    next_tick = rows[0].model_copy(update={"ms": now + 900})
    await journal.ingest(1, [*rows[-2:], next_tick], True, next_tick.ms, datetime.now(UTC))
    async with factory() as db:
        page = await read_page(db, 0, 3, 1)
        assert page.gap is None
        assert [(t.seq, t.ms, t.baseline) for t in page.events] == [
            (1, now + 744, True),
            (2, now + 744, True),
            (3, now + 900, False),
        ]
    rows = await journal.audit_window(1)
    changed = rows.copy()
    changed[1] = rows[1].model_copy(update={"flags": rows[1].flags ^ 128})
    with pytest.raises(Gap, match="HISTORY_CHANGED"):
        await journal.verify_history(1, rows, changed)
    await journal.mark("TRANSPORT")
    with pytest.raises(Gap, match="HISTORY_CHANGED"):
        await journal.ingest(1, rows, True, rows[-1].ms, datetime.now(UTC))
    async with factory() as db:
        assert (await db.execute(text("SELECT head,gap FROM monitor_stream"))).one() == (
            3,
            "HISTORY_CHANGED",
        )


async def test_committed_payload_change_in_inclusive_resend_latches(database_engine):
    factory = async_sessionmaker(database_engine)
    journal = Journal(factory)
    pages = [[Tick.model_validate(t) for t in p] for p in TRACE["pages"]]
    for page in pages:
        await journal.ingest(1, page, True, page[-1].ms, NOW)
    bad = pages[-1].copy()
    bad[0] = bad[0].model_copy(update={"bid": "98"})
    with pytest.raises(Gap, match="CONFLICT"):
        await journal.ingest(1, bad, True, bad[-1].ms, NOW)
    with pytest.raises(Gap, match="HISTORY_CHANGED"):
        await journal.ingest(1, pages[-1], True, pages[-1][-1].ms, NOW)
    async with factory() as db:
        assert (await db.execute(text("SELECT head,gap FROM monitor_stream"))).one() == (
            5,
            "HISTORY_CHANGED",
        )
