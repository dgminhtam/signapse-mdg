"""Backfill closed M5 bars for the isolated P3 Spot P95 check, never tick history."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.binance_monitor import current
from app.db.monitor_bars import append_bars
from app.providers.binance_monitor import BTC, build_binance_spot_candle_provider


async def backfill() -> None:
    settings = get_settings()
    url = make_url(str(settings.database_url))
    if (
        url.host != "127.0.0.1"
        or url.database != "p3g07"
        or not settings.binance_monitoring_enabled
    ):
        raise ValueError("Requires the isolated loopback P3 database")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)
    bars = build_binance_spot_candle_provider(
        settings.binance_rest_base_url, settings.provider_http_timeout_seconds
    )
    step = timedelta(minutes=5)
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    stop = start
    start -= timedelta(days=20) + step
    try:
        async with sessions() as db:
            generation = (await current(db)).generation
        while start < stop:
            end = min(start + 800 * step, stop)
            count = (end - start) // step
            rows = await bars.fetch_candles(BTC, "5m", "5m", start, end, count)
            if [bar.open_time for bar in rows] != [start + i * step for i in range(count)]:
                raise ValueError(f"Incomplete historical batch from {start}")
            async with sessions.begin() as db:
                if (await current(db)).generation != generation:
                    raise ValueError("Generation changed")
                await append_bars(
                    db,
                    generation,
                    "5m",
                    [replace(r, complete=True) for r in rows],
                    datetime.now(UTC),
                    binance=True,
                )
            print(start, count, flush=True)
            start = end
        async with sessions() as db:
            print(await db.scalar(text("SELECT count(*) FROM btc_bar WHERE frame='5m'")))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(backfill())
