import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.db.binance_monitor import Trade, TradeJournal
from app.db.monitor_bars import append_bars
from app.domain.candles import Candle
from app.domain.monitoring import Gap
from app.main import create_app
from app.providers.binance_monitor import BinanceMonitor, _trade_batch, from_ws


def test_last_is_neither_bid_nor_ticker():
    raw = dict(
        e="trade",
        s="BTCUSDT",
        t=7052595621,
        T=1797665095000,
        p="47155.31000000",
        q="0.00010000",
        m=False,
    )
    trade = from_ws(SimpleNamespace(**raw))
    assert trade.last == "47155.31000000"
    for wrong in ({"s": "BTCUSD"}, {"e": "24hrTicker"}, {"e": "aggTrade"}, {"p": "0"}):
        with pytest.raises(ValueError):
            from_ws(SimpleNamespace(**(raw | wrong)))


async def test_backlogged_trades_keep_fifo_and_bound_each_flush(database_engine):
    factory = async_sessionmaker(database_engine)
    journal = TradeJournal(factory)
    async with factory.begin() as db:
        await db.execute(text("UPDATE btc_stream SET interested=true WHERE generation=1"))
    now = datetime.now(UTC)
    queue = asyncio.Queue()
    for i in range(451):
        row = Trade(
            tradeId=1000 + i,
            ms=int(now.timestamp() * 1000),
            last="101" if i == 200 else "99",
            quantity="0.001",
            buyerMaker=False,
        )
        queue.put_nowait((row, now))
    seen = []
    batches = []
    while not queue.empty():
        batch = await _trade_batch(queue, queue.get_nowait())
        assert 1 <= len(batch) <= 200
        batches.append(len(batch))
        seen.extend(batch)
        assert await journal.append(1, 0, batch) == len(seen)
    assert max(batches) > 25
    assert [item.tradeId for item, _ in seen] == list(range(1000, 1451))
    assert await _trade_batch(queue, seen[0]) == [seen[0]]
    assert await journal.append(1, 0, seen[195:205]) == 451
    async with factory() as db:
        edge = await db.execute(
            text(
                "SELECT seq,trade_id,payload->>'last' FROM btc_trade "
                "WHERE seq BETWEEN 200 AND 202 ORDER BY seq"
            )
        )
        assert edge.all() == [(200, 1199, "99"), (201, 1200, "101"), (202, 1201, "99")]


async def test_btc_recovery_and_isolation(database_engine, monkeypatch):
    monkeypatch.setenv("MONITORING_TOKEN", "y" * 40)
    get_settings.cache_clear()
    factory = async_sessionmaker(database_engine)
    journal = TradeJournal(factory)
    monitor = BinanceMonitor(journal, get_settings())
    now = datetime.now(UTC)
    rows = [
        Trade(
            tradeId=7052595621 + i,
            ms=int(now.timestamp() * 1000),
            last=p,
            quantity="0.001",
            buyerMaker=False,
        )
        for i, p in enumerate(["99", "101", "99", "99"])
    ]
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test/v1/monitoring/"
    ) as http:
        assert (await http.get("binance/head")).status_code == 403
        http.headers["Authorization"] = "Bearer " + "y" * 40
        url = "binance/interest?generation=1&enabled=true&"
        assert (await http.put(url + "ownerEpoch=5&revision=0")).status_code == 200
        assert (await http.put(url + "ownerEpoch=4&revision=1")).status_code == 409
        assert (await http.put(url + "ownerEpoch=6&revision=0")).status_code == 409
        assert await journal.append(1, 1, [(rows[0], now)]) == 1
        with pytest.raises(Gap, match="HOLE"):
            await journal.append(1, 1, [(rows[1], now), (rows[3], now)])
        assert (await http.get("binance/head")).json()["head"] == 1

        async def rest(start, limit):
            assert (start, limit) == (7052595621, 3)
            return rows[:3]

        monkeypatch.setattr(monitor, "history", rest)
        await monitor.recover(1, 1, rows[0].tradeId, rows[2])
        assert await journal.append(1, 1, [(r, now) for r in rows]) == 4
        path = "binance/replay?generation=1&after=0&head=3"
        page = (await http.get(path)).json()
        assert page["head"] == 3 and page["gap"] is None
        assert [(r["seq"], r["last"], r["baseline"]) for r in page["events"]] == [
            (1, "99", True),
            (2, "101", False),
            (3, "99", False),
        ]
        assert (await http.get(path.replace("generation=1", "generation=2"))).json()[
            "gap"
        ] == "GENERATION"
        assert (await http.get("head")).json()["head"] == 0
        opened = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        bar = Candle(
            "BTC/USDT",
            "CRYPTO",
            "BINANCE_SPOT",
            "BTCUSDT",
            "1m",
            opened,
            opened + timedelta(minutes=1, milliseconds=-1),
            Decimal(99),
            Decimal(101),
            Decimal(99),
            Decimal(99),
            Decimal(4),
            True,
        )
        async with factory.begin() as db:
            same = replace(
                bar,
                open=Decimal("99.00000000"),
                high=Decimal("101.0"),
                low=Decimal("99.000"),
                close=Decimal("9.900E+1"),
                volume=Decimal("4.0000"),
            )
            assert await append_bars(db, 1, "1m", [bar, bar], now, binance=True) == 1
            assert await append_bars(db, 1, "1m", [same], now, binance=True) == 1
            correction = replace(same, close=Decimal("101.000"))
            assert await append_bars(db, 1, "1m", [correction], now, binance=True) == 2
            assert (await http.get("binance/head")).json()["candleHeads"] == {}
        assert (await http.get("head")).json()["candleHeads"] == {}
        changes = (await http.get("binance/candles?generation=1&frame=1m&after=0&head=2")).json()
        assert [r["revision"] for r in changes] == [1, 2]
        assert all(r["basis"] == "BINANCE_SPOT_LAST" for r in changes)
        assert await journal.expire(now + timedelta(days=1)) == 3
        expired = (await http.get(path)).json()
        assert expired["gap"] == "RETENTION"
        assert expired["events"] == []
        remaining = await http.get("binance/candles?generation=1&frame=1m&after=0&head=2")
        assert remaining.json() == changes
        with pytest.raises(Gap, match="HISTORY_CHANGED"):
            await journal.append(1, 1, [(rows[-1].model_copy(update={"last": "98"}), now)])
        await journal.mark(1, 1, "TRANSPORT")
        assert (await http.get("binance/head")).json()["gap"] == "HISTORY_CHANGED"
        async with factory() as db:
            assert await db.scalar(text("SELECT count(*) FROM btc_trade")) == 1


async def test_history_repairs_interior_holes_without_synthesizing_trades(
    database_engine, monkeypatch
):
    factory = async_sessionmaker(database_engine)
    monitor = BinanceMonitor(TradeJournal(factory), get_settings())
    now = datetime(2026, 1, 22, 0, 2, tzinfo=UTC)
    anchor = datetime(2026, 1, 1, 23, 55, tzinfo=UTC)
    step = timedelta(minutes=5)
    requests = []

    async def fetch(symbol, frame, interval, start, end, limit):
        requests.append((start, end, limit))
        assert frame == interval == "5m" and end <= now and limit <= 800
        return [
            Candle(
                "BTC/USDT",
                "CRYPTO",
                "BINANCE_SPOT",
                "BTCUSDT",
                "5m",
                start + i * step,
                start + (i + 1) * step - timedelta(milliseconds=1),
                *[Decimal(10)] * 5,
                False,
            )
            for i in range(limit)
        ]

    monkeypatch.setattr(monitor.bars, "fetch_candles", fetch)
    assert not await monitor.fill_history(now)
    async with factory.begin() as db:
        await db.execute(text("UPDATE btc_stream SET interested=true"))

    async def broken(*args):
        return (await fetch(*args))[1:]

    monkeypatch.setattr(monitor.bars, "fetch_candles", broken)
    with pytest.raises(Gap, match="M5_HISTORY"):
        await monitor.fill_history(now)
    monkeypatch.setattr(monitor.bars, "fetch_candles", fetch)
    assert await monitor.fill_history(now)
    assert requests[0] == requests[1] == (anchor, anchor + step * 800, 800)
    async with factory.begin() as db:
        await db.execute(text("DELETE FROM btc_bar WHERE change_seq=4"))
    assert await monitor.fill_history(now)
    assert requests[-1][0] == anchor + 3 * step
    async with factory() as db:
        assert await db.scalar(text("SELECT count(*) FROM btc_bar")) == 803
        assert await db.scalar(text("SELECT max(revision) FROM btc_bar")) == 1
        assert await db.scalar(text("SELECT count(*) FROM btc_trade")) == 0


async def test_calendar_window_keeps_actual_availability_and_global_cursor(
    database_engine, monkeypatch
):
    monkeypatch.setenv("MONITORING_TOKEN", "y" * 40)
    get_settings.cache_clear()
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as http:
        url = "/v1/monitoring/binance/calendar"
        assert (await http.get(url)).status_code == 403
        http.headers["Authorization"] = "Bearer " + "y" * 40
        assert (await http.get(url)).status_code == 503
        async with database_engine.begin() as db:
            await db.execute(
                text("""
                INSERT INTO economic_calendar_events(calendar_type,external_event_id,name,currency,
                    scheduled_at,actual,first_actual_seen_at,change_id)
                VALUES ('FOREX','cpi','example','USD',now()-interval '8 seconds','1.2',now(),1),
                       ('FOREX','old','old','USD',now()-interval '3 days',NULL,NULL,2),
                       ('FOREX','later','later','USD',now()+interval '3 days',NULL,NULL,3),
                       ('FOREX','elsewhere','other','EUR',now(),NULL,NULL,4),
                       ('FOREX','fc:cpi','alternative','USD',now(),NULL,NULL,5)
            """)
            )
        response = (await http.get(url)).raise_for_status().json()
        assert response["cursor"] == 4
        (event,) = response["releases"]
        assert event["key"] == "economic-calendar|mdg|FOREX:cpi"
        assert datetime.fromisoformat(event["firstActual"]) - datetime.fromisoformat(
            event["scheduled"]
        ) == timedelta(seconds=8)
        schema = (await http.get("/openapi.json")).json()
        assert "503" in schema["paths"][url]["get"]["responses"]
        assert "firstActual" in schema["components"]["schemas"]["CalendarObservation"]["required"]
