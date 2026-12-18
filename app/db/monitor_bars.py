"""Immutable revisions for native XAUUSD bars from a verified terminal."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.candles import Candle
from app.domain.mt5_schedule import BrokerCandleSchedule
from app.domain.timeframes import TIMEFRAMES

FRAMES = ("1m", "5m", "15m", "1h")


def canonical(value: Decimal) -> str:
    raw = format(value, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


async def append_bars(
    db: AsyncSession, generation: int, frame: str, bars: list[Candle], fetched: datetime
) -> int:
    if frame not in FRAMES:
        raise ValueError("Unsupported native series")
    schedule = BrokerCandleSchedule(TIMEFRAMES[frame])
    # A single writer per frame orders commits, including concurrent corrections.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(71001,:frame)"), {"frame": FRAMES.index(frame)}
    )
    params = dict(g=generation, f=frame)
    seq = int(
        await db.scalar(
            text("""SELECT coalesce(max(change_seq),0) FROM monitor_bar
                       WHERE generation=:g AND frame=:f"""),
            params,
        )
        or 0
    )
    for bar in bars:
        if not bar.complete:
            continue
        end = schedule.end_after(bar.open_time)
        if (
            bar.symbol != "XAU/USD"
            or bar.provider_symbol != "XAUUSD"
            or bar.provider != "MT5_VANTAGE_DEMO"
            or bar.timeframe != frame
            or bar.close_time + timedelta(milliseconds=1) != end
            or end > fetched
        ):
            raise ValueError("Incompatible candle source or boundary")
        prices = [canonical(x) for x in (bar.open, bar.high, bar.low, bar.close, bar.volume)]
        key = dict(**params, t=bar.open_time)
        previous = (
            await db.execute(
                text("""
            SELECT revision,prices,end_exclusive,fetched_at FROM monitor_bar
            WHERE generation=:g AND frame=:f AND opened=:t ORDER BY revision DESC LIMIT 1
        """),
                key,
            )
        ).first()
        if previous and (
            previous.fetched_at > fetched
            or (previous.prices == prices and previous.end_exclusive == end)
        ):
            continue
        seq += 1
        await db.execute(
            text("""
            INSERT INTO monitor_bar(generation,frame,change_seq,opened,end_exclusive,
                revision,prices,fetched_at)
            VALUES(:g,:f,:seq,:t,:end,:rev,CAST(:p AS jsonb),:fetched)
        """),
            dict(
                **key,
                seq=seq,
                end=end,
                rev=previous.revision + 1 if previous else 1,
                p=json.dumps(prices),
                fetched=fetched,
            ),
        )
    return seq
