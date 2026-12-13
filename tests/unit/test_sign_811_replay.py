"""Isolated replay for SIGN-811: historical MT5 count with partial local history."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.cache.candle_cache import CandleCache
from app.domain.candle_schedules import get_candle_schedule
from app.domain.candles import Candle, CandleRequest
from app.domain.errors import ProviderUnavailableError
from app.domain.market_sessions import get_market_session_policy
from app.domain.mt5_time import to_broker_wall
from app.domain.symbols import SupportedSymbol
from app.domain.timeframes import get_timeframe
from app.providers.mt5 import MT5Provider
from app.services.candles import CandleService

MT5 = SupportedSymbol("XAU/USD", "COMMODITY", "MT5_VANTAGE_DEMO", "XAUUSD", True, 2)
CUTOFF = datetime(2007, 8, 13, 21, tzinfo=UTC)
NOW = datetime(2026, 12, 13, tzinfo=UTC)
REQUESTED_COUNT = 75
SCAN_BUDGET = 10_000


class TimedCache(CandleCache):
    def __init__(self) -> None:
        super().__init__()
        self.get_ms = 0.0
        self.cached: Candle | None = None

    async def get(
        self,
        symbol: str,
        timeframe: str,
        provider: str | None = None,
        provider_symbol: str | None = None,
        *,
        now: datetime | None = None,
    ) -> Candle | None:
        started = time.perf_counter()
        try:
            self.cached = await super().get(
                symbol,
                timeframe,
                provider,
                provider_symbol,
                now=now,
            )
            return self.cached
        finally:
            self.get_ms += (time.perf_counter() - started) * 1000


class ReplayRepository:
    def __init__(self, persisted: list[Candle]) -> None:
        self.persisted = persisted
        self.read_ms = 0.0
        self.read_rows: list[int] = []
        self.upserted: list[Candle] = []

    async def get_enabled_symbol(self, symbol: str) -> SupportedSymbol | None:
        return MT5 if symbol == MT5.symbol else None

    async def list_complete(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[Candle]:
        del symbol, timeframe
        started = time.perf_counter()
        rows = [candle for candle in self.persisted if start <= candle.open_time < end]
        self.read_ms += (time.perf_counter() - started) * 1000
        self.read_rows.append(len(rows))
        return rows

    async def upsert_complete(self, candles: list[Candle]) -> None:
        self.upserted.extend(candles)


class TimedProvider:
    def __init__(self, provider: MT5Provider) -> None:
        self.provider = provider
        self.calls = 0
        self.elapsed_ms: list[float] = []

    async def fetch_candles(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        provider_interval: str,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[Candle]:
        self.calls += 1
        started = time.perf_counter()
        try:
            return await self.provider.fetch_candles(
                symbol,
                timeframe,
                provider_interval,
                start,
                end,
                limit,
            )
        finally:
            self.elapsed_ms.append((time.perf_counter() - started) * 1000)


class FakeMT5Feed:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        broker_opens: tuple[datetime, ...],
        reply_plan: tuple[int | None, ...],
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.broker_opens = broker_opens
        self.reply_plan = reply_plan
        self.requests: list[dict[str, object]] = []
        self.task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        try:
            while line := await self.reader.readline():
                fields = line.decode().strip().split("\t")
                if len(fields) != 7 or fields[0] != "RATES":
                    raise AssertionError("unexpected local MT5 request frame")
                started = time.perf_counter()
                index = len(self.requests)
                self.requests.append(
                    {
                        "index": index,
                        "native_start": datetime.fromtimestamp(int(fields[4]), UTC),
                        "native_end": datetime.fromtimestamp(int(fields[5]), UTC),
                        "limit": int(fields[6]),
                    }
                )
                count = self.reply_plan[index] if index < len(self.reply_plan) else 0
                if count is None:
                    await asyncio.Event().wait()
                opens = self.broker_opens[-count:] if count else ()
                bars = [_bar(open_time) for open_time in opens]
                self.writer.write(
                    json.dumps(
                        {
                            "type": "rates",
                            "id": fields[1],
                            "status": "OK",
                            "error": 0,
                            "bars": bars,
                        }
                    ).encode()
                    + b"\n"
                )
                await self.writer.drain()
                self.requests[-1]["bars"] = len(bars)
                self.requests[-1]["reply_ms"] = (time.perf_counter() - started) * 1000
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.writer.close()
        await self.writer.wait_closed()


async def _start_fake_feed(
    tmp_path: Path,
    broker_opens: tuple[datetime, ...],
    reply_plan: tuple[int | None, ...],
    timeout_seconds: float,
) -> tuple[MT5Provider, FakeMT5Feed]:
    token_file = tmp_path / "synthetic-mt5-token"
    token_file.write_text("b" * 64)
    provider = MT5Provider(
        [MT5],
        token_file=token_file,
        host="127.0.0.1",
        port=0,
        timeout_seconds=timeout_seconds,
    )
    await provider.start()
    assert provider._server is not None
    port = provider._server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    now = datetime.now(UTC)
    hello = {
        "type": "hello",
        "version": 1,
        "server": "VantageMarkets-Demo",
        "service": True,
        "algoTrading": False,
        "serverTime": int(to_broker_wall(now).timestamp()),
        "utcTime": int(now.timestamp()),
        "symbols": [MT5.provider_symbol],
    }
    writer.write(b"HELLO " + b"b" * 64 + b"\n" + json.dumps(hello).encode() + b"\n")
    await writer.drain()
    async with asyncio.timeout(1):
        while provider.connection_count == 0:
            await asyncio.sleep(0.001)
    return provider, FakeMT5Feed(reader, writer, broker_opens, reply_plan)


def _bar(open_time: datetime) -> dict[str, object]:
    return {
        "timeRaw": int(to_broker_wall(open_time).timestamp()),
        "o": "650.00",
        "h": "651.00",
        "l": "649.00",
        "c": "650.50",
        "volume": "0",
    }


def _candle(open_time: datetime) -> Candle:
    schedule = get_candle_schedule(MT5, get_timeframe("1d"))
    return Candle(
        MT5.symbol,
        MT5.asset_class,
        MT5.provider,
        MT5.provider_symbol,
        "1d",
        open_time,
        schedule.end_after(open_time) - timedelta(milliseconds=1),
        Decimal("650.00"),
        Decimal("651.00"),
        Decimal("649.00"),
        Decimal("650.50"),
        Decimal("0"),
        True,
    )


def _rpc_summary(requests: list[dict[str, object]]) -> str:
    if not requests:
        return "count=0"
    first = requests[0]
    last = requests[-1]
    return (
        f"count={len(requests)}; first_native="
        f"{first['native_start']}..{first['native_end']}; last_native="
        f"{last['native_start']}..{last['native_end']}; bars="
        f"{[request.get('bars', 'timeout') for request in requests]}; reply_ms="
        f"{[round(float(request['reply_ms']), 3) for request in requests if 'reply_ms' in request]}"
    )


def _bounds(opens: list[datetime] | tuple[datetime, ...]) -> str:
    return "empty" if not opens else f"{opens[0].isoformat()}..{opens[-1].isoformat()}"


@pytest.mark.parametrize(
    ("scenario", "reply_plan", "expected_rows", "expected_stop"),
    [
        ("enough", (75,), 75, "target"),
        ("partial", (45,), 45, "scan_budget"),
        ("empty-pages", (0,), 24, "scan_budget"),
        ("timeout-after-partial", (45, None), None, "provider_failure"),
    ],
)
async def test_sign_811_isolated_partial_history_replay(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
    reply_plan: tuple[int | None, ...],
    expected_rows: int | None,
    expected_stop: str,
) -> None:
    timeframe = get_timeframe("1d")
    assert timeframe is not None
    schedule = get_candle_schedule(MT5, timeframe)
    policy = get_market_session_policy(MT5)
    expected_opens = schedule.latest_opens(CUTOFF, REQUESTED_COUNT, policy, "1d")
    assert len(expected_opens) == REQUESTED_COUNT

    database_opens = expected_opens[-24:]
    database_rows = [_candle(open_time) for open_time in database_opens]
    broker_rows = expected_opens if scenario == "enough" else expected_opens[-45:]
    first_reply_count = reply_plan[0]
    actual_broker_opens = broker_rows[-first_reply_count:] if first_reply_count else ()
    accumulated_opens = sorted(set(database_opens) | set(actual_broker_opens))
    actual_count = 0.05 if scenario == "timeout-after-partial" else 1.0
    mt5_provider, feed = await _start_fake_feed(
        tmp_path,
        broker_rows,
        reply_plan,
        timeout_seconds=actual_count,
    )
    repository = ReplayRepository(database_rows)
    cache = TimedCache()
    timed_provider = TimedProvider(mt5_provider)
    service = CandleService(
        repository,
        timed_provider,
        cache,
        clock=lambda: NOW,
        count_scan_budget=SCAN_BUDGET,
    )
    request = CandleRequest(
        MT5.symbol,
        "1d",
        CUTOFF,
        CUTOFF,
        count=REQUESTED_COUNT,
        count_direction="backward",
    )
    caplog.set_level(logging.INFO, logger="app.services.candle_count")
    result: list[Candle] | None = None
    failure: ProviderUnavailableError | None = None

    try:
        try:
            candle_result = await service.get_candles(request, resolved_symbol=MT5)
            result = candle_result.candles
        except ProviderUnavailableError as exc:
            failure = exc

        record = next(
            record
            for record in reversed(caplog.records)
            if record.name == "app.services.candle_count"
        )
        fields = record.diagnostic_fields
        assert fields["stop_reason"] == expected_stop
        assert len(feed.requests) == timed_provider.calls

        if scenario == "timeout-after-partial":
            assert failure is not None
            assert failure.retryable is True
            assert failure.failure_reason == "INVALID_RESPONSE"
            assert result is None
            assert len(feed.requests) == 2
            assert repository.read_rows == [24, 0]
            assert timed_provider.calls == 2
            assert cache.get_ms >= 0
            # This is the accumulated count before failure, not an HTTP response row count.
            assert fields["returned_rows"] == 45
            # Metrics currently omit the in-flight failing RATES call and page's DB rows.
            assert fields["provider_call_count"] == 1
            assert fields["persisted_rows"] == 24
            print(
                f"SIGN-811 {scenario}: request_bounds={expected_opens[0].isoformat()}.."
                f"{CUTOFF.isoformat()}; cache_hit={cache.cached is not None}; "
                f"cache_ms={cache.get_ms:.3f}; db_bounds={_bounds(database_opens)}; "
                f"db_read_rows={repository.read_rows}; db_ms={repository.read_ms:.3f}; "
                f"adapter_calls={timed_provider.calls}; adapter_ms="
                f"{[round(value, 3) for value in timed_provider.elapsed_ms]}; "
                f"service_calendar_db_provider_ms="
                f"{fields['calendar_ms']}/{fields['db_ms']}/{fields['provider_ms']}; "
                f"pages={fields['page_count']}; scanned={fields['eligible_slots_scanned']}; "
                f"RATES_rpc={_rpc_summary(feed.requests)}; provider_failure="
                f"{failure.failure_reason}; retryable={failure.retryable}; "
                f"accumulated_bounds={_bounds(accumulated_opens)}; "
                f"logged_provider_calls={fields['provider_call_count']}; "
                f"logged_persisted_rows={fields['persisted_rows']}"
            )
        else:
            assert failure is None
            assert result is not None
            assert len(result) == expected_rows
            returned_opens = [candle.open_time for candle in result]
            assert returned_opens == sorted(set(returned_opens))
            assert all(isinstance(request.get("bars"), int) for request in feed.requests)
            if scenario == "enough":
                assert len(result) == REQUESTED_COUNT
                assert fields["stop_reason"] == "target"
            elif scenario == "partial":
                assert len(database_opens) == 24
                assert len(broker_rows) == 45
                assert len(set(database_opens) & set(broker_rows)) == 24
                assert len(set(database_opens) | set(broker_rows)) == 45
                assert returned_opens[0] == broker_rows[0]
                assert returned_opens[-1] == expected_opens[-1]
            else:
                assert returned_opens == list(database_opens)
                # An empty OK page has no end-of-history marker in the adapter contract.
                assert fields["stop_reason"] == "scan_budget"

            print(
                f"SIGN-811 {scenario}: request_bounds={expected_opens[0].isoformat()}.."
                f"{CUTOFF.isoformat()}; cache_hit={cache.cached is not None}; "
                f"cache_ms={cache.get_ms:.3f}; db_bounds={_bounds(database_opens)}; "
                f"db_read_rows={repository.read_rows}; db_ms={repository.read_ms:.3f}; "
                f"adapter_calls={timed_provider.calls}; adapter_ms="
                f"{[round(value, 3) for value in timed_provider.elapsed_ms]}; "
                f"service_calendar_db_provider_ms="
                f"{fields['calendar_ms']}/{fields['db_ms']}/{fields['provider_ms']}; "
                f"pages={fields['page_count']}; scanned={fields['eligible_slots_scanned']}; "
                f"RATES_rpc={_rpc_summary(feed.requests)}; broker_rows="
                f"{fields['provider_rows']} in {_bounds(actual_broker_opens)}; returned="
                f"{fields['returned_rows']}/{REQUESTED_COUNT}; "
                f"returned_bounds={_bounds(returned_opens)}; "
                f"stop_reason={fields['stop_reason']}"
            )
    finally:
        await feed.close()
        await mt5_provider.close()
