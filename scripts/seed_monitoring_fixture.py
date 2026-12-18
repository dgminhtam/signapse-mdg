"""Seed a migrated, empty, disposable MDG integration database for the BE HTTP test."""

import asyncio
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.monitor_bars import append_bars
from app.db.monitoring import Journal
from app.domain.candles import Candle
from app.domain.monitoring import Tick


async def main() -> None:
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine)
    try:
        async with sessions() as db:
            if (await db.scalar(text("SELECT count(*) FROM monitor_tick"))) or (
                await db.scalar(text("SELECT count(*) FROM monitor_bar"))
            ):
                raise ValueError("Expected empty monitoring tables")
        trace = json.loads(Path("docs/fixtures/monitoring-v1.json").read_text())
        ticks = [Tick.model_validate(t) for t in trace["expected"]]
        await Journal(sessions).ingest(1, ticks, True, ticks[-1].ms, datetime.now(UTC))
        seed = datetime(2026, 11, 16, 8, 30, tzinfo=UTC)
        rows = []
        for i, close in enumerate([100, 100, 100, 104, 101, 101]):
            opened = seed + timedelta(minutes=15 * i)
            rows.append(
                Candle(
                    "XAU/USD",
                    "COMMODITY",
                    "MT5_VANTAGE_DEMO",
                    "XAUUSD",
                    "15m",
                    opened,
                    opened + timedelta(minutes=15, milliseconds=-1),
                    Decimal(100),
                    Decimal(105),
                    Decimal(99),
                    Decimal(close),
                    Decimal(0),
                    True,
                )
            )
        async with sessions.begin() as db:
            await append_bars(db, 1, "15m", rows, datetime.now(UTC))
            await append_bars(
                db, 1, "15m", [replace(rows[3], close=Decimal(100))], datetime.now(UTC)
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
