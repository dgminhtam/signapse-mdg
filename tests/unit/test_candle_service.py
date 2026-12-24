import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.cache.candle_cache import CandleCache
from app.domain.candle_schedules import ProviderFetchSection, get_candle_schedule
from app.domain.candles import Candle, CandleRequest
from app.domain.errors import (
    CandleRequestError,
    DatabaseUnavailableError,
    HistoricalPriceNotFoundError,
    ProviderUnavailableError,
)
from app.domain.market_sessions import get_market_session_policy
from app.domain.mt5_time import from_broker_wall
from app.domain.symbols import SupportedSymbol
from app.domain.timeframes import get_timeframe
from app.services.candles import CandleService, _find_gaps, parse_candle_request
from app.services.historical_prices import HistoricalPriceRequest, HistoricalPriceService

BTC = SupportedSymbol("BTC/USD", "CRYPTO", "TWELVE_DATA", "BTC/USD", True, 2)
EUR = SupportedSymbol("EUR/USD", "FOREX", "TWELVE_DATA", "EUR/USD", True, 5)
SPY = SupportedSymbol("SPY", "ETF", "TWELVE_DATA", "SPY", True, 2)
WTI = SupportedSymbol("WTI", "COMMODITY", "TWELVE_DATA", "WTI", True, 2)
YFINANCE_EURUSD = SupportedSymbol("EUR/USD", "FOREX", "YFINANCE", "EURUSD=X", True, 5)
SPY_NYSE = SupportedSymbol(
    "SPY",
    "ETF",
    "TWELVE_DATA",
    "SPY",
    True,
    2,
    "pandas_market_calendars",
    "NYSE",
    "America/New_York",
)
SPY_YFINANCE_NYSE = SupportedSymbol(
    "SPY",
    "ETF",
    "YFINANCE",
    "SPY",
    True,
    2,
    "pandas_market_calendars",
    "NYSE",
    "America/New_York",
)
START = datetime(2026, 6, 19, 0, 0, tzinfo=UTC)


def make_candle(
    open_time: datetime,
    *,
    symbol: SupportedSymbol = BTC,
    complete: bool = True,
    close: str = "10.5",
) -> Candle:
    return Candle(
        symbol=symbol.symbol,
        asset_class=symbol.asset_class,
        provider=symbol.provider,
        provider_symbol=symbol.provider_symbol,
        timeframe="1m",
        open_time=open_time,
        close_time=open_time + timedelta(minutes=1) - timedelta(milliseconds=1),
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal(close),
        volume=Decimal("12.34"),
        complete=complete,
    )


class FakeRepository:
    def __init__(
        self,
        persisted: list[Candle] | None = None,
        symbol: SupportedSymbol | None = BTC,
    ) -> None:
        self.persisted = persisted or []
        self.symbol = symbol
        self.upserted: list[Candle] = []

    async def get_enabled_symbol(self, symbol: str) -> SupportedSymbol | None:
        return self.symbol if self.symbol is not None and self.symbol.symbol == symbol else None

    async def list_complete(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[Candle]:
        del symbol, timeframe, start, end
        return self.persisted

    async def upsert_complete(self, candles: list[Candle]) -> None:
        self.upserted.extend(candles)


class FakeProvider:
    def __init__(self, candles: list[Candle] | None = None) -> None:
        self.candles = candles or []
        self.calls: list[tuple[datetime, datetime, int]] = []

    async def fetch_candles(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        provider_interval: str,
        start: datetime,
        end: datetime,
        limit: int,
    ) -> list[Candle]:
        del symbol, timeframe, provider_interval
        self.calls.append((start, end, limit))
        return [candle for candle in self.candles if start <= candle.open_time < end]


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("days_before", [2, 5, 9])
async def test_mt5_historical_price_handles_weekend_and_holiday_with_bounded_daily_scan(
    warm: bool, days_before: int
) -> None:
    mt5 = SupportedSymbol("EUR/USD", "FOREX", "MT5_VANTAGE_DEMO", "EURUSD", True, 5)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    # Two empty broker slots at the November boundary. Friday closed at 20:59:59.999 UTC.
    opened = datetime(2026, 10, 31, 21, tzinfo=UTC) - timedelta(days=days_before)
    daily = replace(
        make_candle(opened, symbol=mt5),
        timeframe="1d",
        close_time=opened + timedelta(days=1) - timedelta(milliseconds=1),
    )
    provider = FakeProvider([] if warm else [daily])
    repository = FakeRepository([daily] if warm else [], symbol=mt5)
    candles = CandleService(repository, provider, clock=lambda: at)
    service = HistoricalPriceService(candles, clock=lambda: at)
    request = HistoricalPriceRequest(mt5.symbol, at)

    if days_before == 9:
        with pytest.raises(HistoricalPriceNotFoundError):
            await service.get_historical_price(request)
    else:
        result = await service.get_historical_price(request)
        assert result.resolution == "1d"
        assert result.priced_at == opened
        assert result.price == daily.close
        assert repository.upserted == ([] if warm else [daily])
    assert len(provider.calls) <= 6


@pytest.mark.parametrize(
    "now,cutoff,missing",
    [
        ("2026-11-02T08:08:00+00:00", "2026-11-09T00:00:00+00:00", False),
        ("2026-10-31T21:00:00+00:00", "2026-11-09T00:00:00+00:00", False),
        ("2026-11-02T08:08:00+00:00", "2026-10-25T00:00:00+00:00", False),
        ("2026-10-31T21:00:00+00:00", "2026-10-31T21:00:00+00:00", False),
        ("2026-11-02T08:08:00+00:00", "2026-11-09T00:00:00+00:00", True),
    ],
)
@pytest.mark.parametrize("warm", [False, True])
async def test_mt5_weekly_count_uses_existing_opens_and_only_fills_missing_rows(
    now: str, cutoff: str, missing: bool, warm: bool
) -> None:
    mt5 = SupportedSymbol("XAU/USD", "COMMODITY", "MT5_VANTAGE_DEMO", "XAUUSD", True, 2)
    clock = datetime.fromisoformat(now)
    end = datetime.fromisoformat(cutoff)
    frame = get_timeframe("1w")
    assert frame is not None
    schedule = get_candle_schedule(mt5, frame)
    # Native W1 opens are Sunday broker time; build provider history independently of the scan.
    native = datetime(2026, 11, 1, tzinfo=UTC)
    opens = [from_broker_wall(native - timedelta(weeks=i)) for i in range(114)]
    available = sorted(t for t in opens if t <= clock and t < end)
    omitted = available[-50] if missing else None
    candles = [
        Candle(
            mt5.symbol,
            mt5.asset_class,
            mt5.provider,
            mt5.provider_symbol,
            "1w",
            t,
            schedule.end_after(t) - timedelta(milliseconds=1),
            Decimal(10),
            Decimal(11),
            Decimal(9),
            Decimal(10),
            Decimal(0),
            schedule.end_after(t) <= clock,
        )
        for t in available
        if t != omitted
    ]
    provider = FakeProvider(candles)
    repository = FakeRepository([c for c in candles if warm and c.complete], symbol=mt5)
    cache = CandleCache()
    for candle in candles:
        if warm and not candle.complete:
            await cache.put(candle, stored_at=clock)
    service = CandleService(repository, provider, cache, clock=lambda: clock)
    request = CandleRequest(mt5.symbol, "1w", end, end, count=110, count_direction="backward")

    result = await service.get_candles(request)

    assert [c.open_time for c in result.candles] == [t for t in available if t != omitted][-110:]
    assert len(result.candles) == 110 and result.end == end
    expected_calls = (2 - int(warm)) if missing else int(not warm)
    assert len(provider.calls) == expected_calls
    if provider.calls:
        assert provider.calls[0][0] == available[-110]
    if missing:
        assert result.start == available[-111]
        if not warm:
            assert provider.calls[1][0] == available[-111]
            assert provider.calls[1][1] == available[-110]
    if clock in available:
        assert result.candles[-1].open_time == clock and not result.candles[-1].complete


async def test_mt5_count_expands_empty_pages_within_scan_budget() -> None:
    mt5 = SupportedSymbol("XAU/USD", "COMMODITY", "MT5_VANTAGE_DEMO", "XAUUSD", True, 2)
    now = datetime(2026, 11, 2, 8, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(
        FakeRepository(symbol=mt5), provider, clock=lambda: now, count_scan_budget=7
    )
    result = await service.get_candles(
        CandleRequest(mt5.symbol, "1m", now, now, count=1, count_direction="backward")
    )
    assert result.candles == [] and result.end == now
    assert [round((end - start).total_seconds() / 60) for start, end, _ in provider.calls] == [
        1,
        2,
        4,
    ]


def test_parse_candle_request_accepts_aligned_half_open_range() -> None:
    request = parse_candle_request(
        "BTC/USD",
        "1m",
        "2026-06-19T00:00:00Z",
        "2026-06-19T00:02:00Z",
        max_candles=1000,
    )

    assert request == CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=2))


@pytest.mark.parametrize("timeframe", ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1mo"])
def test_parse_candle_request_accepts_supported_timeframes(timeframe: str) -> None:
    request = parse_candle_request(
        "BTC/USD",
        timeframe,
        "2026-06-01T00:00:00Z",
        "2026-06-01T00:01:00Z",
        max_candles=1000,
    )

    assert request.timeframe == timeframe


def test_parse_candle_request_accepts_unaligned_range() -> None:
    request = parse_candle_request(
        "BTC/USD",
        "1m",
        "2026-06-19T00:00:30Z",
        "2026-06-19T00:02:15Z",
        max_candles=1000,
    )

    assert request.start == START + timedelta(seconds=30)
    assert request.end == START + timedelta(minutes=2, seconds=15)


def test_parse_candle_request_defaults_omitted_to_to_captured_now() -> None:
    now = START + timedelta(minutes=2, seconds=17)

    request = parse_candle_request(
        "BTC/USD",
        "1m",
        "2026-06-19T00:00:30Z",
        None,
        max_candles=1000,
        clock=lambda: now,
    )

    assert request.end == now


def test_parse_candle_request_accepts_limit_mode_with_omitted_to() -> None:
    now = START + timedelta(minutes=10)

    request = parse_candle_request(
        "BTC/USD",
        "1m",
        None,
        None,
        raw_limit="3",
        max_candles=1000,
        clock=lambda: now,
    )

    assert request == CandleRequest("BTC/USD", "1m", now, now, 3, "backward")


def test_parse_candle_request_accepts_forward_limit_mode() -> None:
    request = parse_candle_request(
        "BTC/USD",
        "1m",
        "2026-06-19T00:00:30Z",
        None,
        raw_limit="3",
        max_candles=1000,
    )

    assert request == CandleRequest(
        "BTC/USD",
        "1m",
        START + timedelta(seconds=30),
        START + timedelta(seconds=30),
        3,
        "forward",
    )


def test_parse_candle_request_accepts_latest_actual_count_mode() -> None:
    now = START + timedelta(minutes=10)

    request = parse_candle_request(
        "BTC/USD",
        "1m",
        None,
        None,
        raw_count="3",
        max_candles=1000,
        clock=lambda: now,
    )

    assert request.count == 3
    assert request.count_direction == "backward"
    assert request.start == now
    assert request.end == now


def test_parse_candle_request_accepts_forward_actual_count_mode() -> None:
    request = parse_candle_request(
        "BTC/USD",
        "1m",
        "2026-06-19T00:00:30Z",
        None,
        raw_count="3",
        max_candles=1000,
    )

    assert request.count == 3
    assert request.count_direction == "forward"
    assert request.start == START + timedelta(seconds=30)
    assert request.end == START + timedelta(seconds=30)


def test_parse_candle_request_accepts_backward_actual_count_mode() -> None:
    cutoff = START + timedelta(minutes=10)

    request = parse_candle_request(
        "BTC/USD",
        "1m",
        None,
        "2026-06-19T00:10:00Z",
        raw_count="3",
        max_candles=1000,
    )

    assert request.count == 3
    assert request.count_direction == "backward"
    assert request.start == cutoff
    assert request.end == cutoff


def test_parse_candle_request_accepts_maximum_actual_count() -> None:
    request = parse_candle_request(
        "BTC/USD",
        "1m",
        None,
        None,
        raw_count="1000",
        max_candles=1000,
    )

    assert request.count == 1000
    assert request.count_direction == "backward"


@pytest.mark.parametrize(
    ("kwargs", "raw_count"),
    [
        ({}, ""),
        ({}, "0"),
        ({}, "1001"),
        ({}, "1.5"),
        ({}, "abc"),
        ({"raw_limit": "1"}, "1"),
        ({"raw_from": "2026-06-19T00:00:00Z", "raw_to": "2026-06-19T00:01:00Z"}, "1"),
    ],
)
def test_parse_candle_request_rejects_invalid_actual_count_mode(
    kwargs: dict[str, str],
    raw_count: str,
) -> None:
    with pytest.raises(CandleRequestError) as exc_info:
        parse_candle_request(
            "BTC/USD",
            "1m",
            kwargs.pop("raw_from", None),
            kwargs.pop("raw_to", None),
            raw_count=raw_count,
            max_candles=1000,
            **kwargs,
        )

    assert exc_info.value.code == "INVALID_TIME_RANGE"


def test_parse_candle_request_rejects_unsupported_before() -> None:
    with pytest.raises(CandleRequestError) as exc_info:
        parse_candle_request(
            "BTC/USD",
            "1m",
            None,
            None,
            raw_before="2026-06-19T00:10:00Z",
            max_candles=1000,
        )

    assert exc_info.value.code == "INVALID_TIME_RANGE"


@pytest.mark.parametrize(
    ("timeframe", "start", "end", "code"),
    [
        ("2m", "2026-06-19T00:00:00Z", "2026-06-19T00:02:00Z", "UNSUPPORTED_TIMEFRAME"),
        ("h4", "2026-06-19T00:00:00Z", "2026-06-19T04:00:00Z", "UNSUPPORTED_TIMEFRAME"),
        ("1month", "2026-06-01T00:00:00Z", "2026-07-01T00:00:00Z", "UNSUPPORTED_TIMEFRAME"),
        ("1m", None, "2026-06-19T00:02:00Z", "INVALID_TIME_RANGE"),
        ("1m", "2026-06-19T00:00:00Z", "", "INVALID_TIME_RANGE"),
        ("1m", "2026-06-19T00:02:00Z", "2026-06-19T00:02:00Z", "INVALID_TIME_RANGE"),
        ("1m", "2026-06-19T00:00:00+07:00", "2026-06-19T00:02:00Z", "INVALID_TIME_RANGE"),
    ],
)
def test_parse_candle_request_rejects_invalid_contract(
    timeframe: str,
    start: str | None,
    end: str,
    code: str,
) -> None:
    with pytest.raises(CandleRequestError) as exc_info:
        parse_candle_request(
            "BTC/USD",
            timeframe,
            start,
            end,
            max_candles=1000,
        )
    assert exc_info.value.code == code


@pytest.mark.parametrize("raw_limit", ["", "0", "-1", "1.5", "abc", "3"])
def test_parse_candle_request_rejects_invalid_limit_mode(raw_limit: str) -> None:
    with pytest.raises(CandleRequestError) as exc_info:
        parse_candle_request(
            "BTC/USD",
            "1m",
            "2026-06-19T00:00:00Z" if raw_limit == "3" else None,
            "2026-06-19T00:10:00Z",
            raw_limit=raw_limit,
            max_candles=2,
        )

    assert exc_info.value.code == "INVALID_TIME_RANGE"


def test_parse_candle_request_enforces_count_limit() -> None:
    with pytest.raises(CandleRequestError):
        parse_candle_request(
            "BTC/USD",
            "1m",
            "2026-06-19T00:00:00Z",
            "2026-06-19T00:03:00Z",
            max_candles=2,
        )

    parse_candle_request(
        "BTC/USD",
        "4h",
        "2026-06-19T00:00:00Z",
        "2026-06-19T08:00:00Z",
        max_candles=2,
    )
    with pytest.raises(CandleRequestError):
        parse_candle_request(
            "BTC/USD",
            "4h",
            "2026-06-19T00:00:00Z",
            "2026-06-19T12:00:00Z",
            max_candles=2,
        )


def test_parse_candle_request_counts_partial_slots_with_ceiling() -> None:
    with pytest.raises(CandleRequestError):
        parse_candle_request(
            "BTC/USD",
            "1m",
            "2026-06-19T00:00:30Z",
            "2026-06-19T00:02:00Z",
            max_candles=1,
        )
    with pytest.raises(CandleRequestError):
        parse_candle_request(
            "BTC/USD",
            "1m",
            "2026-06-19T00:00:00Z",
            "2026-06-19T00:03:00Z",
            max_candles=2,
        )


def test_parse_candle_request_counts_monthly_range_by_calendar_opens() -> None:
    parse_candle_request(
        "BTC/USD",
        "1mo",
        "2026-01-15T00:00:00Z",
        "2026-03-02T00:00:00Z",
        max_candles=2,
    )
    with pytest.raises(CandleRequestError):
        parse_candle_request(
            "BTC/USD",
            "1mo",
            "2026-01-15T00:00:00Z",
            "2026-03-02T00:00:00Z",
            max_candles=1,
        )


def test_find_gaps_uses_half_open_slots_and_contiguous_ranges() -> None:
    persisted = [make_candle(START + timedelta(minutes=1))]
    timeframe = get_timeframe("1m")
    assert timeframe is not None
    schedule = get_candle_schedule(BTC, timeframe)
    expected = schedule.expected_opens(
        START,
        START + timedelta(minutes=3),
        get_market_session_policy(BTC),
        "1m",
    )

    assert _find_gaps(
        persisted,
        expected,
        schedule,
    ) == (
        ProviderFetchSection(
            START,
            START + timedelta(minutes=1),
            1,
        ),
        ProviderFetchSection(
            START + timedelta(minutes=2),
            START + timedelta(minutes=3),
            1,
        ),
    )


def test_find_gaps_groups_calendar_month_sections() -> None:
    timeframe = get_timeframe("1mo")
    assert timeframe is not None
    schedule = get_candle_schedule(BTC, timeframe)
    expected = schedule.expected_opens(
        datetime(2026, 1, 15, tzinfo=UTC),
        datetime(2026, 4, 2, tzinfo=UTC),
        get_market_session_policy(BTC),
        "1mo",
    )

    assert expected == (
        datetime(2026, 2, 1, tzinfo=UTC),
        datetime(2026, 3, 1, tzinfo=UTC),
        datetime(2026, 4, 1, tzinfo=UTC),
    )
    assert _find_gaps([], expected, schedule) == (
        ProviderFetchSection(
            datetime(2026, 2, 1, tzinfo=UTC),
            datetime(2026, 5, 1, tzinfo=UTC),
            3,
        ),
    )


async def test_service_rejects_exact_schedule_count_before_provider_call() -> None:
    provider = FakeProvider()
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        max_candles=1,
    )

    with pytest.raises(CandleRequestError) as exc_info:
        await service.get_candles(
            CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=2))
        )

    assert exc_info.value.code == "INVALID_TIME_RANGE"
    assert provider.calls == []


async def test_service_skips_provider_on_full_database_hit() -> None:
    persisted = [make_candle(START), make_candle(START + timedelta(minutes=1))]
    repository = FakeRepository(persisted)
    provider = FakeProvider()
    service = CandleService(repository, provider)

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=2))
    )

    assert result.candles == persisted
    assert result.price_display_decimals == 2
    assert provider.calls == []


async def test_service_skips_twelvedata_when_forex_range_is_fully_persisted() -> None:
    persisted = [
        make_candle(START, symbol=EUR),
        make_candle(START + timedelta(minutes=1), symbol=EUR),
    ]
    provider = FakeProvider()
    service = CandleService(FakeRepository(persisted, symbol=EUR), provider)

    result = await service.get_candles(
        CandleRequest("EUR/USD", "1m", START, START + timedelta(minutes=2))
    )

    assert result.candles == persisted
    assert provider.calls == []


async def test_service_recognizes_persisted_offset_hourly_candle() -> None:
    open_time = datetime(2026, 6, 22, 13, 30, tzinfo=UTC)
    persisted = Candle(
        symbol=SPY.symbol,
        asset_class=SPY.asset_class,
        provider=SPY.provider,
        provider_symbol=SPY.provider_symbol,
        timeframe="1h",
        open_time=open_time,
        close_time=open_time + timedelta(hours=1) - timedelta(milliseconds=1),
        open=Decimal("600"),
        high=Decimal("602"),
        low=Decimal("599"),
        close=Decimal("601"),
        volume=Decimal("1000"),
        complete=True,
    )
    provider = FakeProvider()
    service = CandleService(FakeRepository([persisted], symbol=SPY), provider)

    result = await service.get_candles(
        CandleRequest(
            "SPY",
            "1h",
            datetime(2026, 6, 22, 13, 0, tzinfo=UTC),
            datetime(2026, 6, 22, 14, 0, tzinfo=UTC),
        )
    )

    assert result.candles == [persisted]
    assert provider.calls == []


async def test_service_count_recognizes_yfinance_exchange_open_hourly_candles() -> None:
    cutoff = datetime(2026, 6, 22, 17, 0, tzinfo=UTC)
    timeframe = get_timeframe("1h")
    assert timeframe is not None
    policy = get_market_session_policy(SPY_YFINANCE_NYSE)
    schedule = get_candle_schedule(SPY_YFINANCE_NYSE, timeframe)
    expected_opens = schedule.latest_opens(cutoff, 3, policy, "1h")
    fetched = [
        Candle(
            symbol=SPY_YFINANCE_NYSE.symbol,
            asset_class=SPY_YFINANCE_NYSE.asset_class,
            provider=SPY_YFINANCE_NYSE.provider,
            provider_symbol=SPY_YFINANCE_NYSE.provider_symbol,
            timeframe="1h",
            open_time=open_time,
            close_time=open_time + timedelta(hours=1) - timedelta(milliseconds=1),
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("9"),
            close=Decimal("10.5"),
            volume=Decimal("12.34"),
            complete=True,
        )
        for open_time in expected_opens
    ]
    provider = FakeProvider(fetched)
    service = CandleService(
        FakeRepository(symbol=SPY_YFINANCE_NYSE),
        provider,
        clock=lambda: cutoff + timedelta(hours=1),
        count_scan_budget=3,
    )

    result = await service.get_candles(
        CandleRequest(
            "SPY",
            "1h",
            cutoff,
            cutoff,
            count=3,
            count_direction="backward",
        )
    )

    assert [candle.open_time for candle in result.candles] == list(expected_opens)
    assert provider.calls == [
        (expected_opens[0], schedule.end_after(expected_opens[-1]), 4),
    ]


async def test_service_fetches_missing_forex_range_through_selected_provider() -> None:
    fetched = make_candle(START, symbol=EUR, complete=False)
    repository = FakeRepository(symbol=EUR)
    provider = FakeProvider([fetched])
    service = CandleService(
        repository,
        provider,
        clock=lambda: START + timedelta(minutes=10),
    )

    result = await service.get_candles(
        CandleRequest("EUR/USD", "1m", START, START + timedelta(minutes=2))
    )

    assert provider.calls == [(START, START + timedelta(minutes=2), 3)]
    assert result.candles == [repository.upserted[0]]
    assert result.candles[0].provider == "TWELVE_DATA"
    assert result.candles[0].provider_symbol == "EUR/USD"


async def test_service_persists_valid_rows_and_keeps_quarantined_provider_gap() -> None:
    fetched = [
        make_candle(START, symbol=YFINANCE_EURUSD),
        make_candle(START + timedelta(minutes=2), symbol=YFINANCE_EURUSD),
    ]
    repository = FakeRepository(symbol=YFINANCE_EURUSD)
    provider = FakeProvider(fetched)
    service = CandleService(
        repository,
        provider,
        clock=lambda: START + timedelta(minutes=10),
    )

    result = await service.get_candles(
        CandleRequest("EUR/USD", "1m", START, START + timedelta(minutes=3))
    )

    expected_times = [START, START + timedelta(minutes=2)]
    assert [candle.open_time for candle in result.candles] == expected_times
    assert [candle.open_time for candle in repository.upserted] == expected_times
    assert START + timedelta(minutes=1) not in {candle.open_time for candle in result.candles}
    assert provider.calls == [(START, START + timedelta(minutes=3), 4)]


async def test_service_fetches_latest_limit_mode_range() -> None:
    fetched = [
        make_candle(START + timedelta(minutes=7), complete=True),
        make_candle(START + timedelta(minutes=9), complete=True),
    ]
    repository = FakeRepository(symbol=BTC)
    provider = FakeProvider(fetched)
    service = CandleService(repository, provider, clock=lambda: START + timedelta(minutes=20))

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(minutes=10),
            START + timedelta(minutes=10),
            3,
        )
    )

    assert result.start == START + timedelta(minutes=7)
    assert result.end == START + timedelta(minutes=10)
    assert provider.calls == [(START + timedelta(minutes=7), START + timedelta(minutes=10), 4)]
    assert [candle.open_time for candle in result.candles] == [
        START + timedelta(minutes=7),
        START + timedelta(minutes=9),
    ]


async def test_service_fetches_forward_limit_mode_range() -> None:
    fetched = [
        make_candle(START + timedelta(minutes=1), complete=True),
        make_candle(START + timedelta(minutes=3), complete=True),
    ]
    repository = FakeRepository(symbol=BTC)
    provider = FakeProvider(fetched)
    service = CandleService(repository, provider, clock=lambda: START + timedelta(minutes=20))

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(seconds=30),
            START + timedelta(seconds=30),
            3,
            "forward",
        )
    )

    assert result.start == START + timedelta(minutes=1)
    assert result.end == START + timedelta(minutes=4)
    assert provider.calls == [(START + timedelta(minutes=1), START + timedelta(minutes=4), 4)]
    assert [candle.open_time for candle in result.candles] == [
        START + timedelta(minutes=1),
        START + timedelta(minutes=3),
    ]


async def test_service_fetches_actual_rows_backward_before_cutoff() -> None:
    fetched = [
        make_candle(START + timedelta(minutes=7)),
        make_candle(START + timedelta(minutes=9)),
    ]
    provider = FakeProvider(fetched)
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        clock=lambda: START + timedelta(minutes=20),
        count_scan_budget=4,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(minutes=10),
            START + timedelta(minutes=10),
            count=2,
            count_direction="backward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [
        START + timedelta(minutes=7),
        START + timedelta(minutes=9),
    ]
    assert result.start == START + timedelta(minutes=6)
    assert result.end == START + timedelta(minutes=10)
    assert all(end <= START + timedelta(minutes=10) for _, end, _ in provider.calls)


async def test_service_actual_count_excludes_candle_at_backward_cutoff() -> None:
    fetched = [
        make_candle(START + timedelta(minutes=9)),
        make_candle(START + timedelta(minutes=10)),
    ]
    provider = FakeProvider(fetched)
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        clock=lambda: START + timedelta(minutes=20),
        count_scan_budget=2,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(minutes=10),
            START + timedelta(minutes=10),
            count=2,
            count_direction="backward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [
        START + timedelta(minutes=9),
    ]


async def test_service_actual_count_scans_past_provider_gap() -> None:
    fetched = [
        make_candle(START),
        make_candle(START + timedelta(minutes=3)),
    ]
    provider = FakeProvider(fetched)
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        clock=lambda: START + timedelta(minutes=20),
        count_scan_budget=4,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=2,
            count_direction="forward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [
        START,
        START + timedelta(minutes=3),
    ]
    assert result.start == START
    assert result.end == START + timedelta(minutes=4)


async def test_service_actual_count_returns_partial_without_synthetic_rows() -> None:
    provider = FakeProvider([make_candle(START)])
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        clock=lambda: START + timedelta(minutes=20),
        count_scan_budget=2,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=3,
            count_direction="forward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [START]
    assert len(result.candles) < 3


async def test_service_actual_count_caps_provider_page_size() -> None:
    provider = FakeProvider()
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        count_scan_budget=2,
        max_candles=2,
    )

    await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=2,
            count_direction="forward",
        )
    )

    assert provider.calls
    assert all(limit <= 2 for _, _, limit in provider.calls)


async def test_service_actual_count_limits_initial_page_to_requested_count() -> None:
    provider = FakeProvider(
        [
            make_candle(START),
            make_candle(START + timedelta(minutes=1)),
        ]
    )
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        count_scan_budget=8,
        max_candles=9,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=2,
            count_direction="forward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [
        START,
        START + timedelta(minutes=1),
    ]
    assert provider.calls == [
        (START, START + timedelta(minutes=2), 3),
    ]
    assert result.end == START + timedelta(minutes=2)


async def test_service_actual_count_uses_fully_warm_page_without_provider_call() -> None:
    persisted = [
        make_candle(START),
        make_candle(START + timedelta(minutes=1)),
        make_candle(START + timedelta(minutes=2)),
    ]
    repository = FakeRepository(persisted, symbol=BTC)
    provider = FakeProvider()
    service = CandleService(repository, provider, count_scan_budget=3)

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=3,
            count_direction="forward",
        )
    )

    assert result.candles == persisted
    assert provider.calls == []
    assert repository.upserted == []


async def test_service_actual_count_hydrates_partially_warm_page_once() -> None:
    persisted = [make_candle(START)]
    fetched = [
        make_candle(START + timedelta(minutes=1)),
        make_candle(START + timedelta(minutes=2)),
    ]
    repository = FakeRepository(persisted, symbol=BTC)
    provider = FakeProvider(fetched)
    service = CandleService(
        repository,
        provider,
        clock=lambda: START + timedelta(minutes=20),
        count_scan_budget=3,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=3,
            count_direction="forward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [
        START,
        START + timedelta(minutes=1),
        START + timedelta(minutes=2),
    ]
    assert provider.calls == [(START, START + timedelta(minutes=3), 4)]
    assert [candle.open_time for candle in repository.upserted] == [
        START + timedelta(minutes=1),
        START + timedelta(minutes=2),
    ]


async def test_service_actual_count_coalesces_market_closure_provider_window() -> None:
    timeframe = get_timeframe("1h")
    assert timeframe is not None
    cutoff = datetime(2026, 6, 22, 21, 0, tzinfo=UTC)
    policy = get_market_session_policy(SPY_NYSE)
    schedule = get_candle_schedule(SPY_NYSE, timeframe)
    expected_opens = schedule.latest_opens(cutoff, 8, policy, "1h")
    provider = FakeProvider(
        [make_candle(open_time, symbol=SPY_NYSE) for open_time in expected_opens]
    )
    service = CandleService(
        FakeRepository(symbol=SPY_NYSE),
        provider,
        clock=lambda: cutoff + timedelta(hours=1),
        count_scan_budget=8,
        max_candles=9,
    )

    result = await service.get_candles(
        CandleRequest(
            "SPY",
            "1h",
            cutoff,
            cutoff,
            count=8,
            count_direction="backward",
        )
    )

    assert [candle.open_time for candle in result.candles] == list(expected_opens)
    assert provider.calls == [
        (expected_opens[0], schedule.end_after(expected_opens[-1]), 9),
    ]
    assert result.start == expected_opens[0]
    assert result.end == cutoff


async def test_service_actual_count_emits_page_work_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.services.candle_count")
    provider = FakeProvider([make_candle(START)])
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        count_scan_budget=1,
    )

    await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=1,
            count_direction="forward",
        )
    )

    record = next(record for record in caplog.records if record.name == "app.services.candle_count")
    fields = record.diagnostic_fields
    assert fields["page_count"] == 1
    assert fields["eligible_slots_scanned"] == 1
    assert fields["provider_call_count"] == 1
    assert fields["stop_reason"] == "target"


async def test_service_actual_count_emits_partial_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.services.candle_count")
    service = CandleService(
        FakeRepository(symbol=BTC),
        FakeProvider(),
        count_scan_budget=1,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=1,
            count_direction="forward",
        )
    )

    assert result.candles == []
    record = next(record for record in caplog.records if record.name == "app.services.candle_count")
    assert record.diagnostic_fields["stop_reason"] == "scan_budget"


async def test_service_actual_count_emits_provider_failure_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FailingProvider(FakeProvider):
        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            del symbol, timeframe, provider_interval, start, end, limit
            raise ProviderUnavailableError("upstream failure")

    caplog.set_level(logging.INFO, logger="app.services.candle_count")
    service = CandleService(FakeRepository(symbol=BTC), FailingProvider(), count_scan_budget=1)

    with pytest.raises(ProviderUnavailableError):
        await service.get_candles(
            CandleRequest(
                "BTC/USD",
                "1m",
                START,
                START,
                count=1,
                count_direction="forward",
            )
        )

    record = next(record for record in caplog.records if record.name == "app.services.candle_count")
    assert record.diagnostic_fields["stop_reason"] == "provider_failure"


async def test_service_actual_count_emits_cancellation_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BlockingProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            self.started.set()
            await self.release.wait()
            return await super().fetch_candles(
                symbol,
                timeframe,
                provider_interval,
                start,
                end,
                limit,
            )

    caplog.set_level(logging.INFO, logger="app.services.candle_count")
    provider = BlockingProvider()
    service = CandleService(FakeRepository(symbol=BTC), provider, count_scan_budget=1)
    task = asyncio.create_task(
        service.get_candles(
            CandleRequest(
                "BTC/USD",
                "1m",
                START,
                START,
                count=1,
                count_direction="forward",
            )
        )
    )
    await provider.started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    record = next(record for record in caplog.records if record.name == "app.services.candle_count")
    assert record.diagnostic_fields["stop_reason"] == "cancelled"


async def test_service_actual_count_includes_forming_snapshot() -> None:
    forming = make_candle(START, complete=False)
    now = START + timedelta(seconds=30)
    repository = FakeRepository(symbol=BTC)
    service = CandleService(
        repository,
        FakeProvider([forming]),
        clock=lambda: now,
        count_scan_budget=1,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(minutes=1),
            START + timedelta(minutes=1),
            count=1,
            count_direction="backward",
        )
    )

    assert len(result.candles) == 1
    assert result.candles[0].open_time == START
    assert result.candles[0].complete is False
    assert repository.upserted == []


async def test_service_actual_count_prefers_completed_over_cached_forming_snapshot() -> None:
    completed = make_candle(START, close="20")
    forming = make_candle(START, complete=False, close="99")
    now = START + timedelta(seconds=30)
    cache = CandleCache(clock=lambda: now)
    await cache.put(forming)
    repository = FakeRepository([completed], symbol=BTC)
    service = CandleService(
        repository,
        FakeProvider(),
        cache=cache,
        clock=lambda: now,
        count_scan_budget=1,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START,
            START,
            count=1,
            count_direction="forward",
        )
    )

    assert result.candles == [completed]


async def test_service_actual_count_propagates_provider_failure() -> None:
    class FailingProvider(FakeProvider):
        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            del symbol, timeframe, provider_interval, start, end, limit
            raise ProviderUnavailableError("raw provider payload")

    service = CandleService(
        FakeRepository(symbol=BTC),
        FailingProvider(),
        count_scan_budget=1,
    )

    with pytest.raises(ProviderUnavailableError):
        await service.get_candles(
            CandleRequest(
                "BTC/USD",
                "1m",
                START,
                START,
                count=1,
                count_direction="forward",
            )
        )


async def test_service_actual_count_supports_calendar_month_schedule() -> None:
    first = datetime(2026, 2, 1, tzinfo=UTC)
    second = datetime(2026, 3, 1, tzinfo=UTC)
    fetched = [
        Candle(
            "BTC/USD",
            "CRYPTO",
            "TWELVE_DATA",
            "BTC/USD",
            "1mo",
            first,
            datetime(2026, 2, 28, 23, 59, 59, 999000, tzinfo=UTC),
            Decimal("10"),
            Decimal("11"),
            Decimal("9"),
            Decimal("10.5"),
            Decimal("12.34"),
            True,
        ),
        Candle(
            "BTC/USD",
            "CRYPTO",
            "TWELVE_DATA",
            "BTC/USD",
            "1mo",
            second,
            datetime(2026, 3, 31, 23, 59, 59, 999000, tzinfo=UTC),
            Decimal("10"),
            Decimal("11"),
            Decimal("9"),
            Decimal("10.5"),
            Decimal("12.34"),
            True,
        ),
    ]
    provider = FakeProvider(fetched)
    service = CandleService(
        FakeRepository(symbol=BTC),
        provider,
        clock=lambda: datetime(2026, 4, 1, tzinfo=UTC),
        count_scan_budget=2,
    )

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1mo",
            datetime(2026, 1, 15, tzinfo=UTC),
            datetime(2026, 1, 15, tzinfo=UTC),
            count=2,
            count_direction="forward",
        )
    )

    assert [candle.open_time for candle in result.candles] == [first, second]


async def test_service_splits_forex_provider_ranges_around_weekend_close() -> None:
    friday_open = datetime(2026, 6, 19, 20, 0, tzinfo=UTC)
    sunday_open = datetime(2026, 6, 21, 21, 0, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=EUR), provider)

    result = await service.get_candles(
        CandleRequest(
            "EUR/USD",
            "1h",
            friday_open,
            sunday_open + timedelta(hours=1),
        )
    )

    assert result.candles == []
    assert provider.calls == [
        (friday_open, friday_open + timedelta(hours=1), 2),
        (sunday_open, sunday_open + timedelta(hours=1), 2),
    ]


async def test_service_skips_provider_for_closed_only_forex_range() -> None:
    start = datetime(2026, 6, 20, 0, 0, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=EUR), provider)

    result = await service.get_candles(
        CandleRequest("EUR/USD", "1h", start, start + timedelta(hours=24))
    )

    assert result.candles == []
    assert provider.calls == []


async def test_service_requests_only_regular_session_etf_slots() -> None:
    start = datetime(2026, 6, 22, 13, 0, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=SPY), provider)

    result = await service.get_candles(
        CandleRequest("SPY", "1h", start, start + timedelta(hours=8))
    )

    assert result.candles == []
    assert provider.calls == [
        (
            datetime(2026, 6, 22, 13, 30, tzinfo=UTC),
            datetime(2026, 6, 22, 20, 30, tzinfo=UTC),
            8,
        )
    ]


async def test_service_skips_provider_for_exchange_holiday() -> None:
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=SPY_NYSE), provider)

    result = await service.get_candles(
        CandleRequest(
            "SPY",
            "1h",
            datetime(2026, 7, 3, 14, 0, tzinfo=UTC),
            datetime(2026, 7, 3, 16, 0, tzinfo=UTC),
        )
    )

    assert result.candles == []
    assert provider.calls == []


async def test_service_limit_mode_crosses_exchange_holiday_without_closed_fetch() -> None:
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=SPY_NYSE), provider)

    result = await service.get_candles(
        CandleRequest(
            "SPY",
            "1h",
            datetime(2026, 7, 6, 14, 0, tzinfo=UTC),
            datetime(2026, 7, 6, 14, 0, tzinfo=UTC),
            2,
        )
    )

    assert result.candles == []
    assert provider.calls == [
        (
            datetime(2026, 7, 2, 19, 30, tzinfo=UTC),
            datetime(2026, 7, 2, 20, 30, tzinfo=UTC),
            2,
        ),
        (
            datetime(2026, 7, 6, 13, 30, tzinfo=UTC),
            datetime(2026, 7, 6, 14, 30, tzinfo=UTC),
            2,
        ),
    ]


async def test_service_forward_limit_mode_crosses_maintenance_without_closed_fetch() -> None:
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=WTI), provider)

    result = await service.get_candles(
        CandleRequest(
            "WTI",
            "1h",
            datetime(2026, 6, 22, 20, 0, tzinfo=UTC),
            datetime(2026, 6, 22, 20, 0, tzinfo=UTC),
            2,
            "forward",
        )
    )

    assert result.candles == []
    assert result.start == datetime(2026, 6, 22, 20, 30, tzinfo=UTC)
    assert result.end == datetime(2026, 6, 22, 23, 30, tzinfo=UTC)
    assert provider.calls == [
        (
            datetime(2026, 6, 22, 20, 30, tzinfo=UTC),
            datetime(2026, 6, 22, 21, 30, tzinfo=UTC),
            2,
        ),
        (
            datetime(2026, 6, 22, 22, 30, tzinfo=UTC),
            datetime(2026, 6, 22, 23, 30, tzinfo=UTC),
            2,
        ),
    ]


async def test_service_splits_wti_ranges_around_daily_maintenance() -> None:
    start = datetime(2026, 6, 22, 20, 0, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=WTI), provider)

    result = await service.get_candles(
        CandleRequest("WTI", "1h", start, start + timedelta(hours=3))
    )

    assert result.candles == []
    assert provider.calls == [
        (
            datetime(2026, 6, 22, 20, 30, tzinfo=UTC),
            datetime(2026, 6, 22, 21, 30, tzinfo=UTC),
            2,
        ),
        (
            datetime(2026, 6, 22, 22, 30, tzinfo=UTC),
            datetime(2026, 6, 22, 23, 30, tzinfo=UTC),
            2,
        ),
    ]


async def test_service_excludes_persisted_and_cached_closed_session_forex_candles() -> None:
    weekend_open = datetime(2026, 6, 20, 0, 0, tzinfo=UTC)
    weekend = make_candle(weekend_open, symbol=EUR)
    cache = CandleCache(clock=lambda: weekend_open)
    await cache.put(weekend)
    provider = FakeProvider()
    service = CandleService(
        FakeRepository([weekend], symbol=EUR),
        provider,
        cache=cache,
        clock=lambda: weekend_open,
    )

    result = await service.get_candles(
        CandleRequest(
            "EUR/USD",
            "1m",
            weekend_open,
            weekend_open + timedelta(minutes=1),
        )
    )

    assert result.candles == []
    assert provider.calls == []


async def test_service_preserves_non_forex_weekend_gap_behavior() -> None:
    weekend_open = datetime(2026, 6, 20, 0, 0, tzinfo=UTC)
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=BTC), provider)

    await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            weekend_open,
            weekend_open + timedelta(minutes=2),
        )
    )

    assert provider.calls == [(weekend_open, weekend_open + timedelta(minutes=2), 3)]


async def test_service_fetches_only_gaps_and_does_not_synthesize_missing_slots() -> None:
    persisted = [make_candle(START + timedelta(minutes=1), close="20")]
    fetched = [make_candle(START, complete=False)]
    repository = FakeRepository(persisted)
    provider = FakeProvider(fetched)
    service = CandleService(
        repository,
        provider,
        clock=lambda: START + timedelta(minutes=10),
    )

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=3))
    )

    assert provider.calls == [
        (START, START + timedelta(minutes=1), 2),
        (START + timedelta(minutes=2), START + timedelta(minutes=3), 2),
    ]
    assert [candle.open_time for candle in result.candles] == [
        START,
        START + timedelta(minutes=1),
    ]
    assert repository.upserted == [result.candles[0]]


async def test_service_returns_forming_candle_without_persisting_it() -> None:
    forming = make_candle(START, complete=False)
    now = forming.close_time - timedelta(milliseconds=1)
    repository = FakeRepository()
    service = CandleService(
        repository,
        FakeProvider([forming]),
        clock=lambda: now,
    )

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=1))
    )

    assert result.candles[0].complete is False
    assert repository.upserted == []


async def test_service_merges_cached_forming_candle_in_range_without_persisting() -> None:
    current = make_candle(START + timedelta(minutes=1), complete=False, close="20")
    now = current.open_time + timedelta(seconds=1)
    cache = CandleCache(clock=lambda: now)
    await cache.put(current)
    repository = FakeRepository([make_candle(START)])
    provider = FakeProvider()
    service = CandleService(repository, provider, cache=cache, clock=lambda: now)

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=2))
    )

    assert [candle.open_time for candle in result.candles] == [
        START,
        START + timedelta(minutes=1),
    ]
    assert result.candles[1] == current
    assert repository.upserted == []


async def test_service_merges_cached_forming_candle_in_limit_mode() -> None:
    current = make_candle(START + timedelta(minutes=1), complete=False, close="20")
    now = current.open_time + timedelta(seconds=1)
    cache = CandleCache(clock=lambda: now)
    await cache.put(current)
    persisted = make_candle(START)
    repository = FakeRepository([persisted])
    provider = FakeProvider()
    service = CandleService(repository, provider, cache=cache, clock=lambda: now)

    result = await service.get_candles(
        CandleRequest(
            "BTC/USD",
            "1m",
            START + timedelta(minutes=2),
            START + timedelta(minutes=2),
            2,
        )
    )

    assert result.candles == [persisted, current]
    assert repository.upserted == []
    assert provider.calls == []


async def test_service_ignores_cached_forming_candle_outside_range() -> None:
    now = START
    cache = CandleCache(clock=lambda: now)
    await cache.put(make_candle(START + timedelta(minutes=5), complete=False))
    service = CandleService(
        FakeRepository([make_candle(START)]),
        FakeProvider(),
        cache=cache,
        clock=lambda: now,
    )

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=1))
    )

    assert [candle.open_time for candle in result.candles] == [START]


async def test_service_retains_persisted_candle_on_provider_overlap() -> None:
    persisted = make_candle(START, close="10.25")

    class OverlappingProvider(FakeProvider):
        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            del symbol, timeframe, provider_interval, start, end, limit
            return [
                make_candle(START, close="99.00"),
                make_candle(START + timedelta(minutes=1), close="20.00"),
            ]

    service = CandleService(
        FakeRepository([persisted]),
        OverlappingProvider(),
        clock=lambda: START + timedelta(minutes=10),
    )

    result = await service.get_candles(
        CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=2))
    )

    assert [candle.close for candle in result.candles] == [
        Decimal("10.25"),
        Decimal("20.00"),
    ]


async def test_service_rejects_unsupported_symbol_before_provider_call() -> None:
    provider = FakeProvider()
    service = CandleService(FakeRepository(symbol=None), provider)

    with pytest.raises(CandleRequestError) as exc_info:
        await service.get_candles(
            CandleRequest("SOL/USD", "1m", START, START + timedelta(minutes=1))
        )

    assert exc_info.value.code == "UNSUPPORTED_SYMBOL"
    assert provider.calls == []


@pytest.mark.parametrize(
    "error",
    [DatabaseUnavailableError(), ProviderUnavailableError()],
)
async def test_service_propagates_sanitized_boundary_errors(error: Exception) -> None:
    if isinstance(error, DatabaseUnavailableError):

        class FailingRepository(FakeRepository):
            async def get_enabled_symbol(self, symbol: str) -> SupportedSymbol | None:
                del symbol
                raise error

        service = CandleService(FailingRepository(), FakeProvider())
    else:

        class FailingProvider(FakeProvider):
            async def fetch_candles(
                self,
                symbol: SupportedSymbol,
                timeframe: str,
                provider_interval: str,
                start: datetime,
                end: datetime,
                limit: int,
            ) -> list[Candle]:
                del symbol, timeframe, provider_interval, start, end, limit
                raise error

        service = CandleService(FakeRepository(), FailingProvider())

    with pytest.raises(type(error)):
        await service.get_candles(
            CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=1))
        )


async def test_service_single_flights_concurrent_forming_snapshot_misses() -> None:
    now = START + timedelta(seconds=30)
    forming = make_candle(START, complete=False)

    class BlockingProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__([forming])
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            self.started.set()
            await self.release.wait()
            return await super().fetch_candles(
                symbol,
                timeframe,
                provider_interval,
                start,
                end,
                limit,
            )

    provider = BlockingProvider()
    cache = CandleCache(clock=lambda: now)
    service = CandleService(
        FakeRepository(),
        provider,
        cache=cache,
        clock=lambda: now,
    )
    request = CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=1))

    first = asyncio.create_task(service.get_candles(request))
    second = asyncio.create_task(service.get_candles(request))
    await asyncio.wait_for(provider.started.wait(), timeout=1)
    await asyncio.sleep(0)
    assert len(provider.calls) == 0

    provider.release.set()
    results = await asyncio.gather(first, second)

    assert len(provider.calls) == 1
    assert results[0].candles == [forming]
    assert results[1].candles == [forming]


async def test_service_does_not_serve_expired_forming_snapshot_after_refresh_failure() -> None:
    now = [START + timedelta(seconds=30)]
    forming = make_candle(START, complete=False)
    cache = CandleCache(ttl_seconds=5, clock=lambda: now[0])
    await cache.put(forming, stored_at=START)

    class FailingProvider(FakeProvider):
        async def fetch_candles(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            provider_interval: str,
            start: datetime,
            end: datetime,
            limit: int,
        ) -> list[Candle]:
            del symbol, timeframe, provider_interval, start, end, limit
            raise ProviderUnavailableError("raw provider detail")

    service = CandleService(
        FakeRepository(),
        FailingProvider(),
        cache=cache,
        clock=lambda: now[0],
    )
    request = CandleRequest("BTC/USD", "1m", START, START + timedelta(minutes=1))
    now[0] += timedelta(seconds=6)

    with pytest.raises(ProviderUnavailableError):
        await service.get_candles(request)

    assert await cache.get("BTC/USD", "1m", "TWELVE_DATA", "BTC/USD", now=now[0]) is None


async def test_service_limit_one_returns_cached_forming_snapshot_without_provider_call() -> None:
    now = START + timedelta(seconds=30)
    forming = make_candle(START, complete=False)
    cache = CandleCache(clock=lambda: now)
    await cache.put(forming)
    provider = FakeProvider()
    service = CandleService(
        FakeRepository(),
        provider,
        cache=cache,
        clock=lambda: now,
    )

    result = await service.get_candles(CandleRequest("BTC/USD", "1m", now, now, limit=1))

    assert result.candles == [forming]
    assert provider.calls == []


async def test_service_limit_one_returns_latest_completed_candle_without_forming_snapshot() -> None:
    now = START + timedelta(minutes=1, seconds=30)
    completed = make_candle(START + timedelta(minutes=1), complete=True)

    class RangeRepository(FakeRepository):
        async def list_complete(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            start: datetime,
            end: datetime,
        ) -> list[Candle]:
            del symbol, timeframe
            return [candle for candle in self.persisted if start <= candle.open_time < end]

    provider = FakeProvider()
    service = CandleService(
        RangeRepository([completed]),
        provider,
        cache=CandleCache(clock=lambda: now),
        clock=lambda: now,
    )

    result = await service.get_candles(CandleRequest("BTC/USD", "1m", now, now, limit=1))

    assert result.candles == [completed]
    assert provider.calls == []


async def test_service_limit_one_falls_back_to_previous_completed_candle() -> None:
    now = START + timedelta(seconds=30)
    previous = make_candle(START - timedelta(minutes=1), complete=True)

    class RangeRepository(FakeRepository):
        async def list_complete(
            self,
            symbol: SupportedSymbol,
            timeframe: str,
            start: datetime,
            end: datetime,
        ) -> list[Candle]:
            del symbol, timeframe
            return [candle for candle in self.persisted if start <= candle.open_time < end]

    provider = FakeProvider()
    service = CandleService(
        RangeRepository([previous]),
        provider,
        cache=CandleCache(clock=lambda: now),
        clock=lambda: now,
    )

    result = await service.get_candles(CandleRequest("BTC/USD", "1m", now, now, limit=1))

    assert result.candles == [previous]
    assert provider.calls == [(START, START + timedelta(minutes=1), 2)]


async def test_service_limit_one_returns_empty_when_no_eligible_candle_exists() -> None:
    now = START + timedelta(seconds=30)
    provider = FakeProvider()
    service = CandleService(
        FakeRepository(),
        provider,
        cache=CandleCache(clock=lambda: now),
        clock=lambda: now,
    )

    result = await service.get_candles(CandleRequest("BTC/USD", "1m", now, now, limit=1))

    assert result.candles == []
