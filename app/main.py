import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import (
    candle_request_error_handler,
    database_unavailable_handler,
    economic_calendar_request_error_handler,
    historical_price_not_found_handler,
    provider_unavailable_handler,
    quote_request_error_handler,
    unexpected_error_handler,
)
from app.api.openapi import INTERNAL_ERROR_RESPONSE, configure_openapi
from app.api.routes_calendar_webhook import router as calendar_webhook_router
from app.api.routes_candles import router as candles_router
from app.api.routes_economic_calendar import router as economic_calendar_router
from app.api.routes_health import router as health_router
from app.api.routes_historical_price import router as historical_price_router
from app.api.routes_monitoring import router as monitoring_router
from app.api.routes_quotes import get_quote_cache
from app.api.routes_quotes import router as quotes_router
from app.api.routes_stream import router as stream_router
from app.api.routes_symbols import router as symbols_router
from app.core.config import get_settings
from app.core.cronjob import CronjobManager
from app.core.observability import DiagnosticContextMiddleware, configure_logging
from app.db.binance_monitor import TradeJournal
from app.db.monitoring import Journal
from app.db.repositories import PostgresEconomicCalendarRepository, PostgresSymbolRepository
from app.db.session import build_session_factory
from app.domain.economic_calendar import EconomicCalendarProvider
from app.domain.errors import (
    CandleRequestError,
    DatabaseUnavailableError,
    EconomicCalendarRequestError,
    HistoricalPriceNotFoundError,
    ProviderUnavailableError,
    QuoteRequestError,
)
from app.domain.streams import MarketStreamProvider
from app.providers.binance_monitor import BinanceMonitor
from app.providers.binance_spot import BinanceTickSizes
from app.providers.binance_spot_stream import build_binance_spot_stream_provider
from app.providers.finance_calendar import FinanceCalendarProvider
from app.providers.mt5 import PROVIDER as MT5_PROVIDER
from app.providers.mt5 import MT5Provider
from app.providers.mt5_calendar import MT5CalendarProvider
from app.providers.twelvedata_market_data_stream import (
    build_twelvedata_market_data_stream_provider,
)
from app.providers.yfinance_market_data_stream import (
    build_yfinance_market_data_stream_provider,
)
from app.services.calendar_push import CalendarPush
from app.services.economic_calendar_refresh import (
    LOOKAHEAD_DAYS,
    CalendarChangeProbe,
    EconomicCalendarFetchCronjob,
    EconomicCalendarRefreshService,
)
from app.services.stream_manager import StreamManager
from app.services.stream_provider_router import MultiProviderStreamProvider


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    cronjob_manager = CronjobManager()
    database = build_session_factory(settings)
    push: CalendarPush | None = None
    calendar: MT5CalendarProvider | None = None
    if database is not None and settings.economic_calendar_poll_seconds > 0:
        source: EconomicCalendarProvider
        if settings.economic_calendar_provider == "finance_calendar":
            assert settings.finance_calendar_api_key is not None
            source = FinanceCalendarProvider(
                settings.finance_calendar_api_key,
                settings.finance_calendar_base_url,
                settings.provider_http_timeout_seconds,
            )
        else:
            if settings.mt5_token_file is None:
                raise ValueError(
                    "Calendar refresh requires MT5_TOKEN_FILE; set poll seconds to 0 to disable"
                )
            if settings.mt5_calendar_tcp_port == settings.mt5_tcp_port and settings.mt5_enabled:
                raise ValueError("Quote and calendar listeners require separate ports")
            calendar = MT5CalendarProvider(
                token_file=settings.mt5_token_file,
                host=settings.mt5_tcp_host,
                port=settings.mt5_calendar_tcp_port,
                timeout_seconds=settings.mt5_calendar_timeout_seconds,
            )
            source = calendar
        notifications = asyncio.Event() if settings.finance_calendar_webhook_secret else None
        refresh = EconomicCalendarRefreshService(
            provider=source,
            lookahead_days=settings.finance_calendar_lookahead_days
            if calendar is None
            else LOOKAHEAD_DAYS,
            repository=PostgresEconomicCalendarRepository(database[1], notifications=notifications),
            provider_name="FINANCE_CALENDAR" if calendar is None else "MT5_CALENDAR",
        )
        if notifications is not None:
            assert (
                settings.finance_calendar_webhook_secret
                and settings.mdg_calendar_notification_secret
            )
            if (
                isinstance(source, FinanceCalendarProvider)
                and settings.finance_calendar_change_probe_seconds
            ):
                cronjob_manager.register(
                    CalendarChangeProbe(
                        refresh, source.has_changes, settings.finance_calendar_change_probe_seconds
                    )
                )
            push = CalendarPush(
                database[1],
                refresh,
                settings.finance_calendar_webhook_secret,
                settings.mdg_calendar_notification_secret,
                settings.calendar_notification_url,
                notifications,
            )
        cronjob_manager.register(
            EconomicCalendarFetchCronjob(
                refresh, interval_seconds=settings.economic_calendar_poll_seconds
            )
        )
    application.state.calendar_push = push
    application.state.mt5_calendar_provider = calendar
    binance_provider = build_binance_spot_stream_provider(
        settings.binance_ws_base_url,
        settings.provider_ws_reconnect_delay_seconds,
        settings.stream_provider_queue_capacity,
    )
    twelvedata_provider = build_twelvedata_market_data_stream_provider(
        settings.twelvedata_effective_api_keys(),
        queue_capacity=settings.stream_provider_queue_capacity,
        heartbeat_seconds=settings.twelvedata_ws_heartbeat_seconds,
    )
    yfinance_provider = build_yfinance_market_data_stream_provider(
        queue_capacity=settings.stream_provider_queue_capacity,
        reconnect_delay_seconds=settings.provider_ws_reconnect_delay_seconds,
    )
    providers: dict[str, MarketStreamProvider] = {
        "BINANCE_SPOT": binance_provider,
        "TWELVE_DATA": twelvedata_provider,
        "YFINANCE": yfinance_provider,
    }
    mt5: MT5Provider | None = None
    if settings.mt5_enabled:
        if database is None or settings.mt5_token_file is None:
            raise ValueError("MT5 requires DATABASE_URL and MT5_TOKEN_FILE")
        try:
            async with database[1]() as session:
                registry = await PostgresSymbolRepository(session).list_enabled()
            symbols = [
                s.with_mapping(m)
                for s in registry
                for m in s.mappings
                if m.provider == MT5_PROVIDER
            ]
            mt5 = MT5Provider(
                symbols,
                journal=Journal(database[1]),
                token_file=settings.mt5_token_file,
                host=settings.mt5_tcp_host,
                port=settings.mt5_tcp_port,
                timeout_seconds=settings.mt5_request_timeout_seconds,
                queue_capacity=settings.stream_provider_queue_capacity,
            )
            providers[MT5_PROVIDER] = mt5
        except Exception:
            await database[0].dispose()
            raise
    application.state.binance_tick_sizes = BinanceTickSizes(
        settings.binance_rest_base_url, settings.provider_http_timeout_seconds
    )
    application.state.mt5_provider = mt5
    provider = MultiProviderStreamProvider(
        providers,
        queue_capacity=settings.stream_provider_queue_capacity,
    )
    manager = StreamManager(
        provider=provider,
        quote_cache=get_quote_cache(),
        client_queue_capacity=settings.stream_client_queue_capacity,
        idle_grace_seconds=settings.stream_idle_grace_seconds,
        stale_after_seconds=settings.quote_stale_after_seconds,
        freshness_check_seconds=settings.stream_freshness_check_seconds,
    )
    application.state.stream_manager = manager
    application.state.stream_provider = provider
    application.state.binance_stream_provider = binance_provider
    application.state.twelvedata_market_data_stream_provider = twelvedata_provider
    application.state.yfinance_market_data_stream_provider = yfinance_provider
    application.state.cronjob_manager = cronjob_manager
    btc_task = None
    try:
        if mt5 is not None:
            await mt5.start()
            await provider.start_provider(MT5_PROVIDER)
            await manager.start()
        if calendar is not None:
            await calendar.start()
        if push is not None:
            push.start()
        if settings.binance_monitoring_enabled:
            if database is None or not settings.monitoring_token:
                raise ValueError("Binance monitoring requires DATABASE_URL and MONITORING_TOKEN")
            btc_task = asyncio.create_task(
                BinanceMonitor(TradeJournal(database[1]), settings).run()
            )
        await cronjob_manager.start()
        yield
    finally:
        if btc_task:
            btc_task.cancel()
            await asyncio.gather(btc_task, return_exceptions=True)
        await cronjob_manager.stop()
        if push is not None:
            await push.close()
        if calendar is not None:
            await calendar.close()
        await manager.stop()
        if database is not None:
            await database[0].dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    application = FastAPI(
        title="Signapse Market Data Gateway",
        version="0.1.0",
        description=(
            "Normalized market data HTTP contract. No client authentication is implemented; "
            "deploy behind the intended network boundary. Prices/volumes are decimal strings "
            "and timestamps are UTC. x-build-revision identifies the configured producer build; "
            "unknown does not prove a deployed revision. WebSocket /v1/stream is quote-only and "
            "is documented separately in the "
            "[WebSocket contract](https://github.com/dgminhtam/signapse-mdg/blob/main/"
            "docs/spec.md#websocket-stream-contract)."
        ),
        responses={500: INTERNAL_ERROR_RESPONSE},
        lifespan=lifespan,
    )
    application.add_middleware(DiagnosticContextMiddleware)
    application.add_exception_handler(Exception, unexpected_error_handler)
    application.add_exception_handler(
        DatabaseUnavailableError,
        database_unavailable_handler,
    )
    application.add_exception_handler(QuoteRequestError, quote_request_error_handler)
    application.add_exception_handler(CandleRequestError, candle_request_error_handler)
    application.add_exception_handler(
        EconomicCalendarRequestError,
        economic_calendar_request_error_handler,
    )
    application.add_exception_handler(
        HistoricalPriceNotFoundError,
        historical_price_not_found_handler,
    )
    application.add_exception_handler(ProviderUnavailableError, provider_unavailable_handler)
    application.include_router(health_router)
    application.include_router(symbols_router)
    application.include_router(quotes_router)
    application.include_router(candles_router)
    application.include_router(historical_price_router)
    application.include_router(economic_calendar_router)
    application.include_router(calendar_webhook_router)
    application.include_router(stream_router)
    application.include_router(monitoring_router)
    configure_openapi(application, settings)
    return application


app = create_app()
