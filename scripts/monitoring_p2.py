"""Drive a disposable local monitoring journal without MT5 or an external provider."""

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.api.routes_monitoring import monitoring_clock, router
from app.db.monitor_bars import append_bars
from app.db.monitoring import Journal
from app.domain.candles import Candle
from app.domain.monitoring import Tick
from app.domain.mt5_time import to_broker_wall

TRACE = json.loads(Path("docs/fixtures/monitoring-v2.json").read_text())
ACTIONS = ("init", "enter", "leave", "gap", "history", "generation", "trim", "outside", "inside")


def fixed_app() -> FastAPI:
    """Controlled clock, just the monitoring router, no provider lifespan."""
    check_target()
    if os.environ["DATABASE_URL"] != os.environ["TEST_DATABASE_URL"]:
        raise ValueError("DATABASE_URL and TEST_DATABASE_URL must point to the same fixture")
    app = FastAPI()
    app.include_router(router)
    fixed = datetime.fromisoformat(TRACE["clock"])
    app.dependency_overrides[monitoring_clock] = lambda: lambda: fixed
    return app


def check_target() -> None:
    url = make_url(os.environ["TEST_DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1"} or not (url.database or "").startswith("p2"):
        raise ValueError("Requires a loopback disposable p2* test database")


async def drive(action: str, realtime: bool) -> None:
    check_target()
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    try:
        await apply_action(engine, action, realtime)
    finally:
        await engine.dispose()


async def apply_action(engine: AsyncEngine, action: str, realtime: bool) -> None:
    sessions = async_sessionmaker(engine)
    journal = Journal(sessions)
    async with sessions() as db:
        state = (
            await db.execute(text("SELECT * FROM monitor_stream ORDER BY generation DESC LIMIT 1"))
        ).one()
    generation = state.generation
    if action == "gap":
        await journal.disconnected()
        return
    if action == "history":
        await journal.mark("HISTORY_CHANGED", generation)
        return
    if action == "generation":
        async with sessions.begin() as db:
            await db.execute(
                text("INSERT INTO monitor_stream(generation,owner_epoch) VALUES(:g,:e)"),
                dict(g=generation + 1, e=state.owner_epoch),
            )
        return
    if action == "trim":
        await journal.expire(datetime.now(UTC) + timedelta(days=1))
        return
    rows = TRACE["events"]

    def tick(index: int) -> Tick:
        row = rows[index]
        fields = {k: row[k] for k in Tick.model_fields}
        if realtime:
            # Leave the baseline ordinals together, but space out subsequent writes.
            now = datetime.now(UTC) - timedelta(seconds=1 if index < 3 else 0)
            fields["ms"] = int(to_broker_wall(now).timestamp() * 1000)
        return Tick(**fields)

    if action == "init":
        if state.head:
            raise ValueError("Need an empty generation")
        first = tick(0)
        group = [first] + [tick(i).model_copy(update={"ms": first.ms}) for i in (1, 2)]
        await journal.ingest(
            generation,
            group,
            True,
            first.ms,
            datetime.now(UTC) if realtime else datetime.fromisoformat(rows[0]["receivedAt"]),
            baseline=True,
        )
        anchor = group
        index = 3
        if not realtime:
            async with sessions.begin() as db:
                for c in TRACE["candles"]:
                    bar = Candle(
                        "XAU/USD",
                        "COMMODITY",
                        "MT5_VANTAGE_DEMO",
                        "XAUUSD",
                        c["frame"],
                        datetime.fromisoformat(c["openTime"]),
                        datetime.fromisoformat(c["endExclusive"]) - timedelta(milliseconds=1),
                        Decimal(c["open"]),
                        Decimal(c["high"]),
                        Decimal(c["low"]),
                        Decimal(c["close"]),
                        Decimal(c["volume"]),
                        True,
                    )
                    await append_bars(
                        db,
                        generation,
                        c["frame"],
                        [bar],
                        datetime.fromisoformat(c["fetchedAt"]),
                    )
    else:
        if (
            not state.anchor
            or (action == "enter" and state.head != 4)
            or (action == "leave" and state.head != 5)
        ):
            raise ValueError("Run init, enter, leave in order")
        if not realtime and action in {"outside", "inside"}:
            raise ValueError("Extra ticks require --now")
        index = 4 if action in {"enter", "inside"} else 5
        anchor = [Tick.model_validate(t) for t in state.anchor]
    current = tick(index)
    if current.ms <= anchor[-1].ms:
        raise ValueError("Expected time to advance")
    head = await journal.ingest(
        generation,
        [*anchor, current],
        True,
        current.ms,
        datetime.now(UTC) if realtime else datetime.fromisoformat(rows[index]["receivedAt"]),
    )
    print("committed", generation, head, current.bid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--now", action="store_true", help="Generate fresh tick timestamps")
    args = parser.parse_args()
    asyncio.run(drive(args.action, args.now))
