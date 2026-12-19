"""BTCUSDT raw trade acquisition. Only public Spot endpoints are used."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from binance_common.configuration import ConfigurationRestAPI, ConfigurationWebSocketStreams
from binance_sdk_spot.spot import Spot
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.db.binance_monitor import Trade, TradeJournal, current
from app.db.monitor_bars import FRAMES, append_bars
from app.domain.monitoring import Gap
from app.domain.symbols import SupportedSymbol
from app.domain.timeframes import TIMEFRAMES
from app.providers.binance_spot import build_binance_spot_candle_provider

log = logging.getLogger(__name__)
BTC = SupportedSymbol("BTC/USDT", "CRYPTO", "BINANCE_SPOT", "BTCUSDT", True, 2)


def from_ws(row: Any) -> Trade:
    if row.s != "BTCUSDT" or row.e != "trade":
        raise Gap("SOURCE")
    return Trade(tradeId=row.t, ms=row.T, last=row.p, quantity=row.q, buyerMaker=row.m)


async def _trade_batch(
    queue: asyncio.Queue[tuple[Trade, datetime]], first: tuple[Trade, datetime]
) -> list[tuple[Trade, datetime]]:
    """Wait up to 10 ms for small batches. Only drain already queued work past 25."""
    batch = [first]
    loop = asyncio.get_running_loop()
    flush = loop.time() + 0.010
    while len(batch) < 200 and loop.time() < flush:
        try:
            batch.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            if len(batch) >= 25:
                break
            try:
                batch.append(await asyncio.wait_for(queue.get(), flush - loop.time()))
            except TimeoutError:
                break
    return batch


class BinanceMonitor:
    def __init__(self, journal: TradeJournal, settings: Settings):
        self.journal = journal
        self.settings = settings
        self.rest = Spot(
            config_rest_api=ConfigurationRestAPI(
                base_path=settings.binance_rest_base_url.rstrip("/"),
                timeout=round(settings.provider_http_timeout_seconds * 1000),
                retries=0,
            )
        ).rest_api
        self.bars = build_binance_spot_candle_provider(
            settings.binance_rest_base_url, settings.provider_http_timeout_seconds
        )

    async def history(self, start: int, limit: int) -> list[Trade]:
        response = await asyncio.to_thread(
            self.rest.historical_trades, symbol="BTCUSDT", from_id=start, limit=limit
        )
        data: Any = response.data()
        return [
            Trade(
                tradeId=r.id, ms=r.time, last=r.price, quantity=r.qty, buyerMaker=r.is_buyer_maker
            )
            for r in data
        ]

    async def recover(self, g: int, rev: int, cursor: int | None, target: Trade) -> None:
        # Prove the inclusive anchor and a fixed WS endpoint. Never replace missing IDs
        # with a latest price. REST can temporarily lag the socket.
        start = target.tradeId if cursor is None else cursor
        if start > target.tradeId:
            raise Gap("HEAD")
        await self.journal.mark(g, rev, "WARM_UP" if cursor is None else "BACKFILL")
        while True:
            limit = min(1000, target.tradeId - start + 1)
            rows = await self.history(start, limit)
            if not rows or rows[0].tradeId != start or rows[-1].tradeId > target.tradeId:
                raise Gap("ANCHOR")
            if len(rows) < limit or any(t.tradeId != start + i for i, t in enumerate(rows)):
                raise Gap("HOLE")
            done = rows[-1].tradeId == target.tradeId
            if done and rows[-1] != target:
                raise Gap("HISTORY_CHANGED")
            received = datetime.now(UTC)
            await self.journal.append(g, rev, [(t, received) for t in rows], not done)
            if done:
                return
            start = rows[-1].tradeId
            await asyncio.sleep(0.4)

    async def source_enabled(self) -> bool:
        async with self.journal.sessions() as db:
            return bool(
                await db.scalar(
                    text("""
                SELECT EXISTS(SELECT 1 FROM supported_symbols s
                JOIN symbol_provider_mappings m ON s.id=m.supported_symbol_id
                WHERE s.symbol='BTC/USDT' AND s.enabled AND m.is_active
                  AND m.provider='BINANCE_SPOT' AND m.provider_symbol='BTCUSDT')
            """)
                )
            )

    async def acquire(self, g: int, rev: int, cursor: int | None) -> None:
        streams = Spot(
            config_ws_streams=ConfigurationWebSocketStreams(
                stream_url=self.settings.binance_ws_base_url.rstrip("/")
            )
        ).websocket_streams
        queue: asyncio.Queue[tuple[Trade, datetime]] = asyncio.Queue(8192)
        failure = None
        handle = None

        def accept(row: Any) -> None:
            nonlocal failure
            try:
                queue.put_nowait((from_ws(row), datetime.now(UTC)))
            except asyncio.QueueFull:
                failure = "OVERFLOW"
            except AttributeError, ValueError, TypeError:
                failure = "SOURCE"

        try:
            async with asyncio.timeout(15):
                await streams.create_connection()  # type: ignore[no-untyped-call]  # SDK 9.2
                handle = await streams.trade("btcusdt")
                handle.on("message", accept)
            deadline = 0.0
            loop = asyncio.get_running_loop()
            last_seen = loop.time()
            first = True
            while True:
                if loop.time() >= deadline:
                    async with self.journal.sessions() as db:
                        state = await current(db)
                    if (
                        state.interest_revision != rev
                        or state.generation != g
                        or not state.interested
                    ):
                        return
                    if not await self.source_enabled():
                        raise Gap("SOURCE")
                    deadline = loop.time() + 2
                if failure:
                    raise Gap(failure) from None
                try:
                    item = await asyncio.wait_for(queue.get(), 2)
                except TimeoutError:
                    if failure:
                        raise Gap(failure) from None
                    if loop.time() - last_seen > self.settings.quote_stale_after_seconds:
                        raise Gap("STALE") from None
                    continue
                last_seen = loop.time()
                target = item[0]
                if first or cursor is None or target.tradeId > cursor + 1:
                    await self.recover(g, rev, cursor, target)
                    cursor = target.tradeId
                    first = False
                    continue
                batch = await _trade_batch(queue, item)
                if failure:
                    raise Gap(failure) from None
                await self.journal.append(g, rev, batch)
                cursor = max(cursor, *(trade.tradeId for trade, _ in batch))
        finally:
            # SDK 9.2 retains a global registration if only the socket is closed.
            try:
                if handle is not None:
                    await asyncio.wait_for(handle.unsubscribe(), 5)
            finally:
                await asyncio.wait_for(streams.close_connection(), 5)

    async def fill_history(self, now: datetime) -> bool:
        """Repair one missing M5 page including the close at the first session open."""
        step = timedelta(minutes=5)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=20) - step
        end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        async with self.journal.sessions() as db:
            state = await current(db)
            if not state.interested:
                return False
            missing = await db.scalar(
                text("""
                    SELECT slot FROM generate_series(CAST(:start AS timestamptz),
                        CAST(:end AS timestamptz) - interval '5 minutes', interval '5 minutes') slot
                    WHERE NOT EXISTS (SELECT FROM btc_bar WHERE generation=:g
                        AND frame='5m' AND opened=slot)
                    ORDER BY slot LIMIT 1
                """),
                dict(start=start, end=end, g=state.generation),
            )
        if missing is None or not await self.source_enabled():
            return False
        stop = min(end, missing + 800 * step)
        count = (stop - missing) // step
        rows = await self.bars.fetch_candles(BTC, "5m", "5m", missing, stop, count)
        if [r.open_time for r in rows] != [missing + i * step for i in range(count)]:
            raise Gap("M5_HISTORY")
        fetched = datetime.now(UTC)
        async with self.journal.sessions.begin() as db:
            latest = await current(db)
            if (latest.generation, latest.interest_revision) != (
                state.generation,
                state.interest_revision,
            ) or not latest.interested:
                return False
            await append_bars(
                db,
                state.generation,
                "5m",
                [replace(r, complete=True) for r in rows],
                fetched,
                binance=True,
            )
        return True

    async def maintain_history(self) -> None:
        while True:
            try:
                changed = await self.fill_history(datetime.now(UTC))
            except Exception as exc:
                log.warning("Binance M5 history unavailable: %s", type(exc).__name__)
                changed = False
            await asyncio.sleep(1 if changed else 60)

    async def collect_bars(self) -> None:
        initialized: set[tuple[int, str]] = set()
        while True:
            try:
                async with self.journal.sessions() as db:
                    state = await current(db)
                if state.interested and await self.source_enabled():
                    for frame in FRAMES:
                        try:
                            spec = TIMEFRAMES[frame]
                            now = datetime.now(UTC)
                            seconds = int(spec.duration.total_seconds())
                            end = datetime.fromtimestamp(
                                int(now.timestamp()) // seconds * seconds, UTC
                            )
                            key = (state.generation, frame)
                            count = 8 if key in initialized else 128
                            rows = await self.bars.fetch_candles(
                                BTC, frame, frame, end - count * spec.duration, end, count
                            )
                            closed = [replace(r, complete=True) for r in rows if r.close_time < end]
                            if closed:
                                async with self.journal.sessions.begin() as db:
                                    await append_bars(
                                        db,
                                        state.generation,
                                        frame,
                                        closed,
                                        datetime.now(UTC),
                                        binance=True,
                                    )
                                initialized.add(key)
                        except Exception as exc:
                            log.warning("Binance %s unavailable: %s", frame, type(exc).__name__)
                await self.journal.expire(datetime.now(UTC) - timedelta(hours=24))
            except Exception as exc:
                log.warning("Binance candle or retention unavailable: %s", type(exc).__name__)
            await asyncio.sleep(15)

    async def run(self) -> None:
        candles = asyncio.create_task(self.collect_bars())
        history = asyncio.create_task(self.maintain_history())
        try:
            while True:
                state = None
                try:
                    async with self.journal.sessions() as db:
                        state = await current(db)
                    if state.interested and state.gap != "HISTORY_CHANGED":
                        if not await self.source_enabled():
                            raise Gap("SOURCE")
                        await self.acquire(
                            state.generation, state.interest_revision, state.trade_id
                        )
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, Gap) else "TRANSPORT"
                    log.warning("Binance monitoring paused: %s %s", reason, type(exc).__name__)
                    if state is not None:
                        try:
                            await self.journal.mark(
                                state.generation, state.interest_revision, reason
                            )
                        except SQLAlchemyError:
                            log.warning("Unable to persist Binance gap, retrying from durable head")
                    await asyncio.sleep(2)
                await asyncio.sleep(1)
        finally:
            candles.cancel()
            history.cancel()
            await asyncio.gather(candles, history, return_exceptions=True)
