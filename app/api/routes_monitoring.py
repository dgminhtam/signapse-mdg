"""Internal monitoring feed. Live and replay read the same committed rows."""

import asyncio
import hmac
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db_session, get_session_factory
from app.domain.monitoring import Tick


def authorized(value: str) -> bool:
    token = get_settings().monitoring_token
    return bool(token and hmac.compare_digest(value.encode(), token.get_secret_value().encode()))


def require_token(
    auth: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(HTTPBearer(auto_error=False, scheme_name="MonitoringBearer")),
    ],
) -> None:
    if not auth or not authorized(auth.credentials):
        raise HTTPException(403, "Monitoring access denied")


class Error(BaseModel):
    detail: str


router = APIRouter(
    prefix="/v1/monitoring",
    tags=["Monitoring"],
    responses={403: {"model": Error}, 409: {"model": Error}},
)
Session = Annotated[AsyncSession, Depends(get_db_session)]
STREAM = "VantageMarkets-Live 13/XAUUSD/BID"


def utc_now() -> datetime:
    return datetime.now(UTC)


async def monitoring_clock() -> Callable[[], datetime]:
    return utc_now


Clock = Annotated[Callable[[], datetime], Depends(monitoring_clock)]


class Observation(Tick):
    continuityGap: str | None = Field(
        description="Unverified preceding edge. Never infer a crossing through it."
    )
    baseline: bool
    seq: int
    eventTime: datetime
    receivedAt: datetime
    availableAt: datetime


class Page(BaseModel):
    streamId: str
    generation: int
    head: int
    first: int
    gap: str | None
    ownerEpoch: int
    interestRevision: int
    interested: bool
    events: list[Observation]
    candleHeads: dict[str, int]


async def read_page(
    db: AsyncSession,
    after: int | None = None,
    head: int | None = None,
    generation: int | None = None,
    limit: int = 500,
    clock: Callable[[], datetime] = utc_now,
) -> Page:
    state = (
        await db.execute(
            text("""
      SELECT s.*,t.event_time FROM monitor_stream s LEFT JOIN monitor_tick t
        ON t.generation=s.generation AND t.seq=s.head
      ORDER BY s.generation DESC LIMIT 1
    """)
        )
    ).one()
    end = state.head if head is None else head
    cursor = end if after is None else after
    gap = state.gap
    events = []
    if generation is not None and generation != state.generation:
        gap = "GENERATION"
    elif cursor < state.first_seq - 1:
        gap = "RETENTION"
    elif cursor > end or end > state.head:
        gap = "HEAD"
    elif cursor < end:
        rows = (
            await db.execute(
                text("""
          SELECT t.*, (SELECT reason FROM monitor_gap
            WHERE generation=t.generation AND after_seq=t.seq-1
              AND reason NOT IN ('WARM_UP','BACKFILL','INTEREST')
            ORDER BY detected_at,reason LIMIT 1) AS edge_gap
          FROM monitor_tick t WHERE generation=:g AND seq>:a AND seq<=:h
          ORDER BY seq LIMIT :n
        """),
                dict(g=state.generation, a=cursor, h=end, n=limit),
            )
        ).all()
        if [r.seq for r in rows] != list(range(cursor + 1, min(cursor + limit, end) + 1)):
            gap = "HOLE"
        else:
            events = [
                Observation(
                    **r.payload,
                    seq=r.seq,
                    continuityGap=(
                        "UNVERIFIED_LEGACY" if r.seq <= state.legacy_head else r.edge_gap
                    ),
                    baseline=r.ms == state.baseline_ms,
                    eventTime=r.event_time,
                    receivedAt=r.received_at,
                    availableAt=r.available_at,
                )
                for r in rows
            ]
    if not gap:
        if not state.interested or state.event_time is None:
            gap = "WARM_UP"
        elif (
            clock() - state.event_time
        ).total_seconds() > get_settings().quote_stale_after_seconds:
            gap = "STALE"
        elif not state.audited_seq or state.baseline_ms is None:
            gap = "WARM_UP"
    heads = (
        await db.execute(
            text("""
        SELECT frame,max(change_seq) FROM monitor_bar WHERE generation=:g GROUP BY frame
    """),
            dict(g=state.generation),
        )
    ).all()
    return Page(
        candleHeads={row[0]: row[1] for row in heads},
        streamId=STREAM,
        generation=state.generation,
        head=end,
        first=state.first_seq,
        gap=gap,
        ownerEpoch=state.owner_epoch,
        interestRevision=state.interest_revision,
        interested=state.interested,
        events=events,
    )


@router.get("/head", dependencies=[Depends(require_token)])
async def head(db: Session, clock: Clock) -> Page:
    """Committed XAU/Bid watermark. A non-null gap blocks current eligibility."""
    return await read_page(db, clock=clock)


@router.put("/interest", dependencies=[Depends(require_token)])
async def interest(
    db: Session,
    clock: Clock,
    generation: Annotated[int, Query(gt=0, description="Expected stream generation")],
    ownerEpoch: Annotated[int, Query(gt=0, description="Durable BE ownership epoch")],
    revision: Annotated[int, Query(ge=0, description="Expected revision")],
    enabled: Annotated[bool, Query(description="Aggregate BE demand")],
) -> Page:
    """CAS aggregate demand by current generation and revision.

    Only an equal or newer owner epoch may update the interest. A stale writer gets HTTP 409.
    """
    async with db.begin():
        updated = await db.scalar(
            text("""UPDATE monitor_stream SET interested=:enabled,
            interest_revision=interest_revision+1, owner_epoch=:epoch
            WHERE generation=(SELECT max(generation) FROM monitor_stream)
            AND generation=:g AND owner_epoch<=:epoch
            AND interest_revision=:revision RETURNING generation"""),
            dict(g=generation, epoch=ownerEpoch, enabled=enabled, revision=revision),
        )
        if not updated:
            raise HTTPException(409, "Stale interest revision")
        return await read_page(db, clock=clock)


@router.get("/replay", dependencies=[Depends(require_token)])
async def replay(
    db: Session,
    clock: Clock,
    after: Annotated[int, Query(ge=0, description="Exclusive sequence")],
    head: Annotated[int, Query(ge=0, description="Fixed inclusive committed upper bound")],
    generation: Annotated[int, Query(gt=0, description="Expected stream generation")],
    limit: Annotated[int, Query(ge=1, le=500, description="Maximum observations")] = 500,
) -> Page:
    """Replay (after, head]. Stop at a missing sequence or expired prefix."""
    return await read_page(db, after, head, generation, limit, clock)


@router.websocket("/live")
async def live(socket: WebSocket, clock: Clock) -> None:
    header = socket.headers.get("authorization", "")
    if not header.startswith("Bearer ") or not authorized(header[7:]):
        await socket.close(code=1008)
        return
    factory = get_session_factory(get_settings())
    await socket.accept()
    cursor = None
    generation = None
    try:
        while True:
            async with factory() as db:
                page = await read_page(db, cursor, generation=generation, clock=clock)
            await asyncio.wait_for(socket.send_text(page.model_dump_json()), 5)
            if page.gap in {"HEAD", "HOLE", "RETENTION", "GENERATION"}:
                await socket.close(code=1013)
                return
            generation = page.generation
            cursor = page.events[-1].seq if page.events else page.head
            if cursor == page.head:
                await asyncio.sleep(0.25)
    except WebSocketDisconnect, TimeoutError, OSError:
        return


class NativeBar(BaseModel):
    generation: int
    frame: str
    changeSequence: int
    revision: int
    openTime: datetime
    endExclusive: datetime
    fetchedAt: datetime
    availableAt: datetime
    open: str
    high: str
    low: str
    close: str
    volume: str
    basis: Literal["MT5_NATIVE"]
    complete: Literal[True]


@router.get("/candles", dependencies=[Depends(require_token)])
async def candles(
    db: Session,
    frame: Annotated[
        Literal["1m", "5m", "15m", "1h"], Query(description="Native XAUUSD timeframe")
    ],
    generation: Annotated[int, Query(gt=0, description="Source generation")],
    after: Annotated[int, Query(ge=0, description="Exclusive series change sequence")],
    head: Annotated[int, Query(ge=0, description="Inclusive candleHeads watermark")],
) -> list[NativeBar]:
    """Read up to 500 committed native revisions in (after, head]. Never a forming bar."""
    rows = (
        await db.execute(
            text("""
        SELECT * FROM monitor_bar WHERE generation=:g AND frame=:f
        AND change_seq>:a AND change_seq<=:h ORDER BY change_seq LIMIT 500
    """),
            dict(g=generation, f=frame, a=after, h=head),
        )
    ).all()
    if after > head or [r.change_seq for r in rows] != list(
        range(after + 1, min(head, after + 500) + 1)
    ):
        raise HTTPException(409, "Incomplete revision history")
    return [
        NativeBar(
            generation=generation,
            frame=frame,
            changeSequence=r.change_seq,
            revision=r.revision,
            openTime=r.opened,
            endExclusive=r.end_exclusive,
            fetchedAt=r.fetched_at,
            availableAt=r.available_at,
            open=r.prices[0],
            high=r.prices[1],
            low=r.prices[2],
            close=r.prices[3],
            volume=r.prices[4],
            basis="MT5_NATIVE",
            complete=True,
        )
        for r in rows
    ]
