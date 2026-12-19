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
from app.providers.binance_monitor import BinanceMonitor, from_ws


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
            assert (
                await append_bars(
                    db, 1, "1m", [bar, bar, replace(bar, close=Decimal(101))], now, binance=True
                )
                == 2
            )
            assert (await http.get("binance/head")).json()["candleHeads"] == {}
        assert (await http.get("head")).json()["candleHeads"] == {}
        changes = (await http.get("binance/candles?generation=1&frame=1m&after=0&head=2")).json()
        assert [r["revision"] for r in changes] == [1, 2]
        assert all(r["basis"] == "BINANCE_SPOT_LAST" for r in changes)
        assert await journal.expire(now + timedelta(days=1)) == 3
        assert (await http.get(path)).json()["gap"] == "RETENTION"
        with pytest.raises(Gap, match="HISTORY_CHANGED"):
            await journal.append(1, 1, [(rows[-1].model_copy(update={"last": "98"}), now)])
        await journal.mark(1, 1, "TRANSPORT")
        assert (await http.get("binance/head")).json()["gap"] == "HISTORY_CHANGED"
        async with factory() as db:
            assert await db.scalar(text("SELECT count(*) FROM btc_trade")) == 1
