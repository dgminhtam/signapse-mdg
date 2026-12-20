"""Drive a subscribed BTC/USDT journal offline in an isolated P2 database.

Use outside to seed or refresh LAST 99, then pair for 101 and 99 in one
millisecond. repeat resends the committed anchor without creating a new trade.
"""

import argparse
import asyncio
import os
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.db.binance_monitor import Trade, TradeJournal, current

ACTIONS = ("outside", "pair", "repeat")
FIRST_ID = 7_052_595_621


async def drive(action: str, at: datetime | None = None) -> int:
    url = make_url(os.environ["TEST_DATABASE_URL"])
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"localhost", "127.0.0.1"}
        or not (url.database or "").startswith("p2")
        or url.query
    ):
        raise ValueError("Requires a loopback disposable p2* test database")
    engine = create_async_engine(url)
    try:
        return await apply_action(engine, action, at)
    finally:
        await engine.dispose()


async def apply_action(engine: AsyncEngine, action: str, at: datetime | None = None) -> int:
    if action not in ACTIONS or (at is not None and at.tzinfo is None):
        raise ValueError("Expected a fixture action and an offset-aware timestamp")
    sessions = async_sessionmaker(engine)
    async with sessions() as db:
        state = await current(db)
        if not state.interested:
            raise ValueError("Enable aggregate BTC monitoring interest first")
        anchor = None
        if state.head:
            payload = await db.scalar(
                text("SELECT payload FROM btc_trade WHERE generation=:g AND seq=:h"),
                dict(g=state.generation, h=state.head),
            )
            anchor = Trade.model_validate(payload)
            if anchor.tradeId != state.trade_id:
                raise ValueError("Invalid trade cursor")
        elif action != "outside":
            raise ValueError("Seed with outside before advancing the fixture")
    received = at or datetime.now(UTC)
    ms = int(received.timestamp() * 1000)
    if anchor is not None and (anchor.last != "99" or ms < anchor.ms):
        raise ValueError("Expected an outside anchor and a monotonic fixture clock")
    items = [(anchor, received)] if anchor is not None else []
    first = FIRST_ID if anchor is None else anchor.tradeId + 1
    prices = {"outside": ["99"], "pair": ["101", "99"], "repeat": []}[action]
    for index, price in enumerate(prices):
        trade = Trade(tradeId=first + index, ms=ms, last=price, quantity="0.001", buyerMaker=False)
        items.append((trade, received))
    journal = TradeJournal(sessions)
    head = await journal.append(state.generation, state.interest_revision, items)
    print("BTC/USDT LAST", state.generation, "head", head, "tradeId", items[-1][0].tradeId)
    return head


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--at", type=datetime.fromisoformat, help="Fixed ISO instant with offset")
    args = parser.parse_args()
    asyncio.run(drive(args.action, args.at))
