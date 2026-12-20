"""Read-only audit of a fixed committed BTCUSDT prefix against public historicalTrades."""

import argparse
import asyncio
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.binance_monitor import Trade, TradeJournal, current
from app.providers.binance_monitor import BinanceMonitor


async def verify(after: int, head: int | None) -> None:
    settings = get_settings()
    if not settings.database_url:
        raise ValueError("Set DATABASE_URL to the isolated verification database")
    engine = create_async_engine(settings.database_url)
    try:
        factory = async_sessionmaker(engine)
        provider = BinanceMonitor(TradeJournal(factory), settings)
        async with factory() as db:
            state = await current(db)
        end = state.head if head is None else head
        if not state.first_seq - 1 <= after < end <= state.head:
            raise ValueError("Range unavailable")
        first_id = state.trade_id - state.head + 1
        print(
            "UTC", datetime.now(UTC), "generation", state.generation, "head", end, "gap", state.gap
        )
        for offset in range(after, end, 1000):
            limit = min(end - offset, 1000)
            async with factory() as db:
                rows = (
                    await db.execute(
                        text("""
                    SELECT seq,trade_id,payload FROM btc_trade
                    WHERE generation=:g AND seq>:offset AND seq<=:end ORDER BY seq
                """),
                        dict(g=state.generation, offset=offset, end=offset + limit),
                    )
                ).all()
            actual = await provider.history(first_id + offset, limit)
            if len(rows) != limit or len(actual) != limit:
                raise ValueError(f"Missing trades after {offset}")
            for i, (row, trade) in enumerate(zip(rows, actual, strict=True)):
                if (
                    row.seq != offset + i + 1
                    or row.trade_id != first_id + offset + i
                    or Trade.model_validate(row.payload) != trade
                ):
                    raise ValueError(f"Trade mismatch at seq {row.seq}")
            await asyncio.sleep(0.5)
        print("matched", end - after, "trade IDs", first_id + after, first_id + end - 1)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--head", type=int)
    args = parser.parse_args()
    asyncio.run(verify(args.after, args.head))
