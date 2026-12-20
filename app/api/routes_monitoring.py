"""Internal monitoring feed. Live and replay read the same committed rows."""

import asyncio
import hmac
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.binance_monitor import STREAM as BTC_STREAM
from app.db.binance_monitor import Trade
from app.db.models import EconomicCalendarEventModel
from app.db.repositories import PostgresEconomicCalendarRepository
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


class FeedPage(BaseModel):
    streamId: str
    generation: int
    head: int
    first: int
    gap: str | None
    ownerEpoch: int
    interestRevision: int
    interested: bool
    candleHeads: dict[str, int]


class Page(FeedPage):
    events: list[Observation]


class SpotObservation(Trade):
    seq: int
    baseline: bool
    continuityGap: str | None
    eventTime: datetime
    receivedAt: datetime
    availableAt: datetime


class SpotPage(FeedPage):
    events: list[SpotObservation]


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
    await serve_live(socket, clock, False)


async def serve_live(socket: WebSocket, clock: Clock, binance: bool) -> None:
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
                page: Page | SpotPage
                if binance:
                    page = await spot_page(db, clock, cursor, generation=generation)
                else:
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
    basis: Literal["MT5_NATIVE", "BINANCE_SPOT_LAST"]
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
    return await read_bars(db, frame, generation, after, head, False)


async def read_bars(
    db: AsyncSession, frame: str, generation: int, after: int, head: int, binance: bool
) -> list[NativeBar]:
    table = "btc_bar" if binance else "monitor_bar"
    rows = (
        await db.execute(
            text(f"""
        SELECT * FROM {table} WHERE generation=:g AND frame=:f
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
            basis="BINANCE_SPOT_LAST" if binance else "MT5_NATIVE",
            complete=True,
        )
        for r in rows
    ]


async def spot_page(
    db: AsyncSession,
    clock: Callable[[], datetime],
    after: int | None = None,
    head: int | None = None,
    generation: int | None = None,
    limit: int = 500,
) -> SpotPage:
    state = (
        await db.execute(
            text("""
        SELECT s.*,t.payload FROM btc_stream s LEFT JOIN btc_trade t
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
            SELECT * FROM btc_trade WHERE generation=:g AND seq>:cursor AND seq<=:end
            ORDER BY seq LIMIT :limit
        """),
                dict(g=state.generation, cursor=cursor, end=end, limit=limit),
            )
        ).all()
        if [r.seq for r in rows] != list(range(cursor + 1, min(end, cursor + limit) + 1)):
            gap = "HOLE"
        else:
            events = [
                SpotObservation(
                    **r.payload,
                    seq=r.seq,
                    baseline=r.seq == 1,
                    continuityGap=None,
                    eventTime=datetime.fromtimestamp(r.payload["ms"] / 1000, UTC),
                    receivedAt=r.received_at,
                    availableAt=r.available_at,
                )
                for r in rows
            ]
    if not gap:
        if not state.interested or not state.payload:
            gap = "WARM_UP"
        elif (
            clock().timestamp() - state.payload["ms"] / 1000
            > get_settings().quote_stale_after_seconds
        ):
            gap = "STALE"
    heads = (
        await db.execute(
            text("""
        SELECT frame,max(change_seq) FROM btc_bar WHERE generation=:g GROUP BY frame
    """),
            dict(g=state.generation),
        )
    ).all()
    return SpotPage(
        streamId=BTC_STREAM,
        generation=state.generation,
        head=end,
        first=state.first_seq,
        interested=state.interested,
        ownerEpoch=state.owner_epoch,
        interestRevision=state.interest_revision,
        gap=gap,
        candleHeads={r[0]: r[1] for r in heads},
        events=events,
    )


class CalendarObservation(BaseModel):
    key: str
    scheduled: datetime
    actual: str | None
    firstActual: datetime | None = Field(
        description="First observation of actual, never inferred from scheduled time."
    )
    changed: datetime
    change: int = Field(gt=0)


class CalendarWindow(BaseModel):
    observed: datetime
    start: datetime
    through: datetime
    cursor: int = Field(gt=0)
    releases: list[CalendarObservation]


@router.get(
    "/binance/calendar",
    dependencies=[Depends(require_token)],
    responses={
        503: {"model": Error, "description": "No recent calendar or insufficient time span"}
    },
)
async def spot_calendar(db: Session, clock: Clock) -> CalendarWindow:
    """Join BTC candidate releases to BE by exact economic-calendar key at the same sync cursor.

    UTC window covers 26 hours before and 24 hours after observation, inclusive.
    Candidates are USD, BTC and USDT. BE owns relevance, revision checks and mandatory gates.
    A missing actual timestamp cannot clear a confirmation gate.
    """
    observed = clock()
    start = observed - timedelta(hours=26)
    through = observed + timedelta(hours=24)
    model = EconomicCalendarEventModel
    visible = PostgresEconomicCalendarRepository.visible_for(
        get_settings().economic_calendar_provider
    )
    coverage = (
        select(func.max(model.change_id).label("cursor"))
        .where(visible)
        .having(
            func.max(model.last_seen_at) > observed - timedelta(hours=1),
            func.min(model.scheduled_at) < start,
            func.max(model.scheduled_at) > through,
        )
        .cte()
    )
    query = (
        select(
            coverage.c.cursor,
            model.calendar_type,
            model.external_event_id,
            model.scheduled_at,
            model.actual,
            model.first_actual_seen_at,
            model.last_changed_at,
            model.change_id,
        )
        .select_from(coverage)
        .outerjoin(
            model,
            and_(
                visible,
                model.scheduled_at.between(start, through),
                model.currency.in_(("USD", "BTC", "USDT")),
            ),
        )
        .order_by(model.change_id)
    )
    result = (await db.execute(query)).all()
    if not result:
        raise HTTPException(503, "Calendar coverage unavailable")
    return CalendarWindow(
        observed=observed,
        start=start,
        through=through,
        cursor=result[0].cursor,
        releases=[
            CalendarObservation(
                key=f"economic-calendar|mdg|{r.calendar_type}:{r.external_event_id}",
                scheduled=r.scheduled_at,
                actual=r.actual,
                firstActual=r.first_actual_seen_at,
                changed=r.last_changed_at,
                change=r.change_id,
            )
            for r in result
            if r.change_id is not None
        ],
    )


@router.get("/binance/head", dependencies=[Depends(require_token)])
async def spot_head(db: Session, clock: Clock) -> SpotPage:
    """BTC/USDT Spot LAST committed head and native UTC kline watermarks."""
    return await spot_page(db, clock)


@router.put("/binance/interest", dependencies=[Depends(require_token)])
async def spot_interest(
    db: Session,
    clock: Clock,
    generation: Annotated[int, Query(gt=0, description="BTC stream generation")],
    ownerEpoch: Annotated[int, Query(gt=0, description="BE demand owner epoch")],
    revision: Annotated[int, Query(ge=0, description="Expected interest revision")],
    enabled: Annotated[bool, Query(description="Aggregate BTC/USDT demand")],
) -> SpotPage:
    """Persist demand independently of chart clients. Reject stale owners and revisions."""
    async with db.begin():
        changed = await db.scalar(
            text("""
            UPDATE btc_stream SET interested=:enabled,owner_epoch=:epoch,
              interest_revision=interest_revision+1,
              gap=CASE WHEN gap='HISTORY_CHANGED' THEN gap
                       WHEN interested<>:enabled THEN 'WARM_UP' ELSE gap END
            WHERE generation=:g AND generation=(SELECT max(generation) FROM btc_stream)
            AND owner_epoch<=:epoch AND interest_revision=:r RETURNING generation
        """),
            dict(enabled=enabled, epoch=ownerEpoch, g=generation, r=revision),
        )
        if not changed:
            raise HTTPException(409, "Stale BTC interest")
        return await spot_page(db, clock)


@router.get("/binance/replay", dependencies=[Depends(require_token)])
async def spot_replay(
    db: Session,
    clock: Clock,
    after: Annotated[int, Query(ge=0, description="Exclusive journal sequence")],
    head: Annotated[int, Query(ge=0, description="Fixed inclusive journal head")],
    generation: Annotated[int, Query(gt=0, description="BTC stream generation")],
    limit: Annotated[int, Query(ge=1, le=500, description="Maximum trades")] = 500,
) -> SpotPage:
    """BTCUSDT raw trades in (after, head]. Trade IDs differ from journal sequences."""
    return await spot_page(db, clock, after, head, generation, limit)


@router.websocket("/binance/live")
async def spot_live(socket: WebSocket, clock: Clock) -> None:
    await serve_live(socket, clock, True)


@router.get("/binance/candles", dependencies=[Depends(require_token)])
async def spot_bars(
    db: Session,
    frame: Annotated[
        Literal["1m", "5m", "15m", "1h"], Query(description="Binance UTC kline interval")
    ],
    generation: Annotated[int, Query(gt=0, description="BTC stream generation")],
    after: Annotated[int, Query(ge=0, description="Exclusive change sequence")],
    head: Annotated[int, Query(ge=0, description="Inclusive candle head")],
) -> list[NativeBar]:
    """Read complete BTCUSDT kline revisions. A missing revision returns HTTP 409."""
    return await read_bars(db, frame, generation, after, head, True)
