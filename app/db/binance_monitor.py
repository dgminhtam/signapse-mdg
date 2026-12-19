"""One locked head per BTCUSDT generation, committed before any consumer reads it."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.monitoring import Gap, Price

STREAM = "BINANCE_SPOT/BTCUSDT/LAST"


class Trade(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    tradeId: int = Field(ge=0, le=2**63 - 1)
    ms: int = Field(gt=0, lt=253402300800000)
    last: Price
    quantity: Price
    buyerMaker: bool

    @field_validator("last", "quantity")
    @classmethod
    def positive(cls, v: str) -> str:
        if Decimal(v) <= 0:
            raise ValueError("Non-positive trade")
        return v


async def current(db: AsyncSession, lock: bool = False) -> Any:
    return (
        await db.execute(
            text(
                "SELECT * FROM btc_stream ORDER BY generation DESC LIMIT 1"
                + (" FOR UPDATE" if lock else "")
            )
        )
    ).one()


class TradeJournal:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def mark(self, generation: int, revision: int, reason: str) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                text("""
              WITH changed AS (
                UPDATE btc_stream SET gap=:why WHERE generation=:g AND interest_revision=:r
                AND gap IS DISTINCT FROM 'HISTORY_CHANGED' AND gap IS DISTINCT FROM :why
                RETURNING generation,head)
              INSERT INTO btc_gap(generation,after_seq,reason)
              SELECT generation,head,:why FROM changed
            """),
                dict(g=generation, r=revision, why=reason),
            )

    async def append(
        self,
        generation: int,
        revision: int,
        items: list[tuple[Trade, datetime]],
        catching_up: bool = False,
    ) -> int:
        if not items:
            raise Gap("EMPTY")
        try:
            async with self.sessions.begin() as db:
                state = await current(db, True)
                if (
                    state.generation != generation
                    or state.interest_revision != revision
                    or not state.interested
                ):
                    raise Gap("INTEREST")
                if state.gap == "HISTORY_CHANGED":
                    raise Gap("HISTORY_CHANGED")
                cursor = state.trade_id
                head = int(state.head)
                new: dict[int, Trade] = {}
                batch: list[dict[str, object]] = []
                old = {}
                if cursor is not None and min(t.tradeId for t, _ in items) <= cursor:
                    old = dict(
                        (
                            await db.execute(
                                text("""
                        SELECT trade_id,payload FROM btc_trade WHERE generation=:g
                        AND trade_id BETWEEN :lo AND :hi
                    """),
                                dict(
                                    g=generation,
                                    lo=min(t.tradeId for t, _ in items),
                                    hi=min(cursor, max(t.tradeId for t, _ in items)),
                                ),
                            )
                        )
                        .tuples()
                        .all()
                    )
                for trade, received in items:
                    key = trade.tradeId
                    if trade.ms > int(received.timestamp() * 1000) + 5000:
                        raise Gap("CLOCK")
                    if cursor is not None and key <= cursor:
                        if key not in new and key not in old:
                            raise Gap("RETENTION")
                        if new.get(key) != trade and old.get(key) != trade.model_dump():
                            raise Gap("HISTORY_CHANGED")
                        continue
                    if cursor is not None and key != cursor + 1:
                        raise Gap("HOLE")
                    new[key] = trade
                    cursor = key
                    head += 1
                    batch.append(
                        dict(g=generation, s=head, k=key, p=trade.model_dump_json(), at=received)
                    )
                if batch:
                    await db.execute(
                        text("""
                        INSERT INTO btc_trade(generation,seq,trade_id,payload,received_at)
                        VALUES(:g,:s,:k,CAST(:p AS jsonb),:at)
                    """),
                        batch,
                    )
                await db.execute(
                    text("""UPDATE btc_stream SET trade_id=:k,head=:s,
                    checked_at=clock_timestamp(),gap=:gap WHERE generation=:g"""),
                    dict(k=cursor, s=head, g=generation, gap="BACKFILL" if catching_up else None),
                )
                return head
        except Gap as exc:
            await self.mark(generation, revision, str(exc))
            raise

    async def expire(self, before: datetime) -> int:
        async with self.sessions.begin() as db:
            state = await current(db, True)
            rows = (
                await db.execute(
                    text("""
              WITH prefix AS (
                SELECT seq,received_at FROM btc_trade WHERE generation=:g AND seq<:head
                ORDER BY seq LIMIT 10000
              )
              DELETE FROM btc_trade WHERE generation=:g AND seq<(
                SELECT coalesce(min(seq) FILTER(WHERE received_at>=:cutoff),max(seq)+1) FROM prefix
              ) RETURNING seq
            """),
                    dict(g=state.generation, head=state.head, cutoff=before),
                )
            ).all()
            if rows:
                await db.execute(
                    text("UPDATE btc_stream SET first_seq=first_seq+:n WHERE generation=:g"),
                    dict(g=state.generation, n=len(rows)),
                )
            return len(rows)
