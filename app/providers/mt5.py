"""Authenticated local TCP adapter for a chart-independent MQL5 Service."""

import asyncio
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db.monitor_bars import FRAMES, append_bars
from app.db.monitoring import Journal
from app.domain.candles import Candle
from app.domain.errors import ProviderUnavailableError
from app.domain.market_sessions import ALWAYS_OPEN_SESSION
from app.domain.monitoring import Gap, Tick, reconcile
from app.domain.mt5_schedule import BrokerCandleSchedule
from app.domain.mt5_time import from_broker_wall, to_broker_wall
from app.domain.quotes import ProviderQuoteBatch, Quote
from app.domain.streams import (
    ProviderSignal,
    ProviderStreamEvent,
    QuoteInterest,
    StreamInterest,
    StreamQuote,
)
from app.domain.symbols import SupportedSymbol
from app.domain.timeframes import TIMEFRAMES, candle_close_time, get_timeframe
from app.providers.normalization import parse_decimal

PROVIDER = "MT5_VANTAGE_DEMO"
SUPPORTED_VANTAGE_SERVERS = ("VantageMarkets-Demo", "VantageMarkets-Live 13")
FRAME_LIMIT = 65536
PAGE_SIZE = 128
logger = logging.getLogger(__name__)


def number(value: object, *, positive: bool = True) -> Decimal:
    parsed = parse_decimal(value, positive=positive)
    if parsed is None:
        raise ValueError("Invalid MT5 decimal")
    return parsed


def integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("Invalid MT5 integer")
    return value


class MT5Provider:
    def __init__(
        self,
        symbols: list[SupportedSymbol],
        *,
        token_file: Path,
        host: str,
        port: int,
        timeout_seconds: float = 15,
        queue_capacity: int = 1024,
        journal: Journal | None = None,
    ) -> None:
        self.journal = journal
        self.symbols = {s.provider_symbol: s for s in symbols}
        if any(any(c in name for c in "\t\r\n") for name in self.symbols):
            raise ValueError("Invalid MT5 registry symbol")
        self.events: asyncio.Queue[ProviderStreamEvent] = asyncio.Queue(queue_capacity)
        self._token = token_file.read_text().strip()
        if len(self._token) < 32 or not self.symbols:
            raise ValueError("MT5 requires a private token and registry mappings")
        self._host, self._port = host, port
        self._timeout = timeout_seconds
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._clients: set[asyncio.Task[Any]] = set()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._rpc_lock = asyncio.Lock()
        self._latest: dict[str, Quote] = {}
        self._connected = False
        self._tick_sizes: dict[str, Decimal] = {}
        self._last_sequence = 0
        self.rpc_count = 0
        self.tick_count = 0
        self.connection_count = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._accept, self._host, self._port, limit=FRAME_LIMIT
        )

    async def _line(self, reader: asyncio.StreamReader) -> bytes:
        line = await asyncio.wait_for(reader.readline(), 30)
        if not line or len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
            raise ValueError("Invalid MT5 frame")
        return line.rstrip(b"\r\n")

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._clients.add(task)
        bars: asyncio.Task[None] | None = None
        monitor: asyncio.Task[None] | None = None
        owned = False
        try:
            first = await asyncio.wait_for(self._line(reader), 5)
            if not hmac.compare_digest(first, f"HELLO {self._token}".encode()) or self._writer:
                return
            hello = json.loads(await asyncio.wait_for(self._line(reader), 5))
            now = datetime.now(UTC)
            if (
                hello.get("type") != "hello"
                or hello.get("version") != 1
                or hello.get("server") not in SUPPORTED_VANTAGE_SERVERS
                or hello.get("service") is not True
                or hello.get("algoTrading") is not False
            ):
                raise ValueError("MT5 handshake mismatch")
            server_utc = from_broker_wall(datetime.fromtimestamp(integer(hello["serverTime"]), UTC))
            terminal_utc = datetime.fromtimestamp(integer(hello["utcTime"]), UTC)
            if (
                abs((server_utc - now).total_seconds()) > 15
                or abs((terminal_utc - now).total_seconds()) > 15
            ):
                raise ValueError("MT5 clock mismatch")
            if set(hello["symbols"]) != set(self.symbols) or self._writer is not None:
                raise ValueError("MT5 symbol allowlist mismatch")
            raw_steps = hello.get("tickSizes")
            self._tick_sizes = {
                name: step
                for name in self.symbols
                if isinstance(raw_steps, dict)
                and (step := parse_decimal(raw_steps.get(name), positive=True)) is not None
            }
            self._writer = writer
            self._connected = True
            self._last_sequence = 0
            self.connection_count += 1
            owned = True
            if self.journal and "XAUUSD" in self.symbols:
                if (
                    hello.get("monitoring") == 1
                    and hello.get("probe") is True
                    and hello["server"] == "VantageMarkets-Live 13"
                    and hello.get("mode") == "REAL"
                    and hello.get("basis") == "BID"
                    and self.symbols["XAUUSD"].symbol == "XAU/USD"
                ):
                    # A killed gateway cannot persist its own disconnect. Mark the
                    # boundary before the first new page even in that case.
                    await self.journal.disconnected()
                    monitor = asyncio.create_task(self._monitor(writer, self.journal))
                    bars = asyncio.create_task(self._native_bars(self.journal))
                else:
                    await self.journal.mark("SOURCE")
            while True:
                message = json.loads(await self._line(reader))
                kind = message.get("type")
                if kind == "tick":
                    await self._tick(message)
                elif kind in ("rates", "ticks"):
                    if kind == "ticks":
                        seq = integer(message["seq"])
                        if monitor is None or seq <= self._last_sequence:
                            raise ValueError("Unexpected monitoring sequence")
                        self._last_sequence = seq
                    future = self._pending.get(message.get("id", ""))
                    if future is not None and not future.done():
                        future.set_result(message)
                elif kind == "status" and type(message.get("connected")) is bool:
                    was_connected = self._connected
                    self._connected = message["connected"]
                    if was_connected and not self._connected:
                        await self._signal()
                        if monitor:
                            # Reconnect with a new handshake and re-audit the durable cursor.
                            break
                else:
                    raise ValueError("Unknown MT5 message")
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            SQLAlchemyError,
            TimeoutError,
            OSError,
            OverflowError,
        ):
            logger.warning("MT5 connection closed: invalid frame, clock, timeout or disconnect")
        finally:
            if bars:
                bars.cancel()
                await asyncio.gather(bars, return_exceptions=True)
            if monitor:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                if self.journal:
                    try:
                        await self.journal.disconnected()
                    except SQLAlchemyError:
                        logger.warning("Cannot record monitoring disconnect")
            if owned:
                self._writer = None
                self._connected = False
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(
                            ProviderUnavailableError(failure_reason="REQUEST_FAILED")
                        )
                await self._signal()
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            if task is not None:
                self._clients.discard(task)

    async def _native_bars(self, journal: Journal) -> None:
        # Independent of quote ACK. Recheck a shared native window for corrections.
        initialized: set[tuple[int, str]] = set()
        while self._connected:
            await asyncio.sleep(1)
            try:
                async with journal.sessions() as db:
                    state = (
                        await db.execute(
                            text(
                                "SELECT generation,interested FROM monitor_stream "
                                "ORDER BY generation DESC LIMIT 1"
                            )
                        )
                    ).one()
                if not state.interested:
                    continue
                for frame in FRAMES:
                    try:
                        now = datetime.now(UTC)
                        spec = TIMEFRAMES[frame]
                        end = BrokerCandleSchedule(spec).latest_opens(
                            now, 1, ALWAYS_OPEN_SESSION, frame
                        )[0]
                        key = (state.generation, frame)
                        count = 8 if key in initialized else PAGE_SIZE
                        rows = await self.fetch_candles(
                            self.symbols["XAUUSD"],
                            frame,
                            frame,
                            end - count * spec.duration,
                            end,
                            count,
                        )
                        if rows:
                            async with journal.sessions.begin() as db:
                                await append_bars(
                                    db, state.generation, frame, rows, datetime.now(UTC)
                                )
                            initialized.add(key)
                    except ProviderUnavailableError, ValueError:
                        logger.warning("Native candle window unavailable: %s", frame)
                await asyncio.sleep(14)
            except SQLAlchemyError:
                logger.warning("Monitoring candle store unavailable")

    async def _page(
        self, writer: asyncio.StreamWriter, command: str, generation: int, start: int, until: int
    ) -> tuple[str, int, list[Tick]]:
        request = uuid4().hex
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request] = future
        try:
            writer.write(f"{command}\t{request}\t{generation}\t{start}\t{until}\n".encode())
            await writer.drain()
            result = await asyncio.wait_for(future, self._timeout)
        finally:
            self._pending.pop(request, None)
        fixed = integer(result["until"])
        if result["type"] != "ticks" or (until and fixed != until):
            raise Gap("ORDER")
        page = [Tick.model_validate(t) for t in result["ticks"]]
        reconcile([], page, generation, integer(result["generation"]), result["complete"] is True)
        if start and page[0].ms != start:
            raise Gap("ANCHOR")
        if page[-1].ms > fixed or (page[-1].ms < fixed and page[-1].ms <= start):
            raise Gap("PARTIAL")
        return request, fixed, page

    async def _probe(
        self, writer: asyncio.StreamWriter, generation: int, start: int, until: int
    ) -> list[Tick]:
        result: list[Tick] = []
        anchor: list[Tick] = []
        while True:
            _, until, page = await self._page(writer, "PROBE", generation, start, until)
            result.extend(reconcile(anchor, page, generation, generation, True))
            if len(result) > 5000:
                raise Gap("OVERFLOW")
            start = page[-1].ms
            if start == until:
                return result
            anchor = [tick for tick in page if tick.ms == start]

    async def _warm_up(
        self, writer: asyncio.StreamWriter, journal: Journal, generation: int, revision: int
    ) -> None:
        await journal.mark("WARM_UP", generation)
        seed = await self._probe(writer, generation, 0, 0)
        start = seed[0].ms
        await asyncio.sleep(1)
        first = await self._probe(writer, generation, start, 0)
        end = first[-1].ms
        if start == end:
            return
        while True:
            await asyncio.sleep(5)
            second = await self._probe(writer, generation, start, end)
            logger.info(
                "Monitoring warm-up generation=%d start=%d end=%d rows=%d/%d match=%s",
                generation,
                start,
                end,
                len(first),
                len(second),
                first == second,
            )
            if first == second:
                await journal.ingest(
                    generation,
                    second,
                    True,
                    end,
                    datetime.now(UTC),
                    baseline=True,
                    interest_revision=revision,
                )
                return
            async with journal.sessions() as db:
                if not await db.scalar(
                    text("""
                    SELECT interested AND interest_revision=:rev FROM monitor_stream
                    WHERE generation=:g AND generation=(SELECT max(generation) FROM monitor_stream)
                """),
                    dict(rev=revision, g=generation),
                ):
                    return
            first = second

    async def _monitor(self, writer: asyncio.StreamWriter, journal: Journal) -> None:
        until = 0
        next_trim = next_audit = 0.0
        loop = asyncio.get_running_loop()
        try:
            while self._connected and not writer.is_closing():
                async with journal.sessions() as db:
                    state = (
                        await db.execute(
                            text("SELECT * FROM monitor_stream ORDER BY generation DESC LIMIT 1")
                        )
                    ).one()
                generation = state.generation
                if not state.interested or state.gap == "HISTORY_CHANGED":
                    until = 0
                    await asyncio.sleep(1)
                    continue
                if not state.anchor:
                    until = 0
                    await self._warm_up(writer, journal, generation, state.interest_revision)
                    next_audit = 0.0
                    continue
                if loop.time() >= next_audit:
                    expected = await journal.audit_window(generation)
                    if not expected:
                        raise Gap("ANCHOR")
                    historical = await self._probe(
                        writer, generation, expected[0].ms, expected[-1].ms
                    )
                    await journal.verify_history(generation, expected, historical)
                    next_audit = loop.time() + (0 if len(expected) >= 475 else 5)
                if loop.time() >= next_trim:
                    trimmed = await journal.expire(datetime.now(UTC) - timedelta(hours=24))
                    next_trim = loop.time() + (0 if trimmed == 5000 else 60)
                start = state.anchor[-1]["ms"]
                request, until, page = await self._page(writer, "TICKS", generation, start, until)
                await journal.ingest(
                    generation,
                    page,
                    True,
                    until,
                    datetime.now(UTC),
                    interest_revision=state.interest_revision,
                )
                last = page[-1]
                writer.write(f"ACK\t{request}\t{last.ms}\t{last.ordinal}\n".encode())
                await writer.drain()
                if last.ms == until:
                    until = 0
                    await asyncio.sleep(0.1)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError, SQLAlchemyError) as exc:
            logger.warning("Monitoring stopped: %s", type(exc).__name__)
            try:
                await journal.mark(str(exc) if isinstance(exc, Gap) else "TRANSPORT")
            finally:
                writer.close()

    async def _signal(self) -> None:
        signal = ProviderSignal(
            "RECONNECTING",
            tuple(
                QuoteInterest(s.symbol, s.provider, s.provider_symbol)
                for s in self.symbols.values()
            ),
            datetime.now(UTC),
        )
        try:
            self.events.put_nowait(signal)
        except asyncio.QueueFull:
            logger.warning("MT5 status queue full")

    async def _tick(self, message: dict[str, Any]) -> None:
        symbol = self.symbols[message["symbol"]]
        sequence = integer(message["seq"])
        if sequence <= self._last_sequence:
            raise ValueError("MT5 sequence went backwards")
        self._last_sequence = sequence
        if message.get("connected") is not True:
            return
        timestamp = from_broker_wall(
            datetime.fromtimestamp(integer(message["timeMscRaw"]) / 1000, UTC)
        )
        received = datetime.now(UTC)
        if timestamp > received + timedelta(seconds=5):
            raise ValueError("MT5 quote is in the future")
        bid = number(message["bid"])
        number(message["ask"])
        previous = self._latest.get(symbol.provider_symbol)
        if previous is not None and previous.provider_time is not None:
            if timestamp < previous.provider_time or (
                timestamp == previous.provider_time and bid == previous.price
            ):
                return
        quote = Quote(
            symbol.symbol,
            symbol.asset_class,
            PROVIDER,
            symbol.provider_symbol,
            bid,
            None,
            timestamp,
            received,
            freshness_at=timestamp,
        )
        self._latest[symbol.provider_symbol] = quote
        self.tick_count += 1
        try:
            await asyncio.wait_for(self.events.put(StreamQuote(quote)), 1)
        except TimeoutError as exc:
            raise ValueError("MT5 ingestion backpressure") from exc

    def tick_size(self, provider_symbol: str) -> Decimal | None:
        return self._tick_sizes.get(provider_symbol) if self._connected else None

    async def fetch_latest_prices(self, provider_symbols: list[str]) -> ProviderQuoteBatch:
        quotes = {
            s: self._latest[s] for s in provider_symbols if self._connected and s in self._latest
        }
        return ProviderQuoteBatch(
            {s: q.price for s, q in quotes.items()},
            frozenset(set(provider_symbols) - quotes.keys()),
            {(PROVIDER, s): q for s, q in quotes.items()},
        )

    async def subscribe_quote(self, symbol: SupportedSymbol) -> None:
        if symbol.provider_symbol not in self.symbols:
            raise ProviderUnavailableError(failure_reason="PROVIDER_NOT_CONFIGURED")
        quote = self._latest.get(symbol.provider_symbol)
        if quote is not None and self._connected:
            await self.events.put(StreamQuote(quote))

    async def unsubscribe(self, interest: StreamInterest) -> None:
        pass  # Capture remains active without subscribers.

    async def fetch_candles(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        provider_interval: str,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[Candle]:
        frame = get_timeframe(timeframe)
        if frame is None or symbol.provider_symbol not in self.symbols:
            raise ProviderUnavailableError(failure_reason="INVALID_RESPONSE")
        rows: list[Candle] = []
        cursor = start
        try:
            async with asyncio.timeout(self._timeout):
                async with self._rpc_lock:
                    while cursor < end:
                        writer = self._writer
                        if writer is None or not self._connected:
                            raise ValueError("MT5 is disconnected")
                        request_id = uuid4().hex
                        future: asyncio.Future[dict[str, Any]] = (
                            asyncio.get_running_loop().create_future()
                        )
                        self._pending[request_id] = future
                        native_start = ceil(to_broker_wall(cursor).timestamp())
                        native_end = ceil(to_broker_wall(end).timestamp())
                        command = (
                            f"RATES\t{request_id}\t{symbol.provider_symbol}\t{timeframe}\t"
                            f"{native_start}\t{native_end}\t{PAGE_SIZE}\n"
                        )
                        writer.write(command.encode())
                        self.rpc_count += 1
                        try:
                            await writer.drain()
                            result = await future
                        finally:
                            self._pending.pop(request_id, None)
                        if result.get("status") == "LOADING":
                            await asyncio.sleep(0.2)
                            continue
                        if result.get("status") != "OK" or result.get("error") != 0:
                            raise ValueError("MT5 history loading or failed")
                        bars = result["bars"]
                        if not isinstance(bars, list) or len(bars) > PAGE_SIZE:
                            raise ValueError("MT5 history page too large")
                        logger.debug(
                            "MT5 page %s %s rows=%s first=%s last=%s",
                            symbol.symbol,
                            timeframe,
                            len(bars),
                            bars[0].get("timeRaw") if bars else None,
                            bars[-1].get("timeRaw") if bars else None,
                        )
                        previous_time = cursor - timedelta(microseconds=1)
                        for bar in bars:
                            raw_open = datetime.fromtimestamp(integer(bar["timeRaw"]), UTC)
                            opened = from_broker_wall(raw_open)
                            close_raw = candle_close_time(raw_open, frame)
                            closed = from_broker_wall(close_raw)
                            if opened <= previous_time or not cursor <= opened < end:
                                raise ValueError("MT5 returned unordered or out-of-range candles")
                            o, h, low, c = (number(bar[k]) for k in ("o", "h", "l", "c"))
                            if not low <= min(o, c) <= max(o, c) <= h:
                                raise ValueError("MT5 returned invalid OHLC")
                            rows.append(
                                Candle(
                                    symbol.symbol,
                                    symbol.asset_class,
                                    PROVIDER,
                                    symbol.provider_symbol,
                                    timeframe,
                                    opened,
                                    closed,
                                    o,
                                    h,
                                    low,
                                    c,
                                    number(bar["volume"], positive=False),
                                    closed <= datetime.now(UTC),
                                )
                            )
                            previous_time = opened
                        if len(bars) < PAGE_SIZE:
                            break
                        cursor = rows[-1].open_time + timedelta(seconds=1)
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            TimeoutError,
            OSError,
            OverflowError,
        ) as exc:
            logger.warning(
                "MT5 candle request failed: %s %s %s", symbol.symbol, timeframe, str(exc)
            )
            raise ProviderUnavailableError(
                failure_reason="INVALID_RESPONSE", retryable=True
            ) from exc
        return rows

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._writer is not None:
            self._writer.close()
        tasks = list(self._clients)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
