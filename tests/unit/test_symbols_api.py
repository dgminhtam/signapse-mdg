from collections.abc import AsyncIterator
from unittest.mock import Mock

import pytest
from binance_sdk_spot.rest_api.models import ExchangeInfoResponse
from httpx import ASGITransport, AsyncClient

from app.api.routes_symbols import get_symbol_service
from app.core.config import Settings, get_settings
from app.domain.errors import DatabaseUnavailableError
from app.domain.symbols import SupportedSymbol
from app.main import app
from app.providers.binance_spot import BinanceTickSizes


class StubSymbolService:
    def __init__(
        self,
        symbols: list[SupportedSymbol] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._symbols = symbols or []
        self._error = error

    async def list_supported_symbols(self) -> list[SupportedSymbol]:
        if self._error is not None:
            raise self._error
        return self._symbols


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as test_client:
        yield test_client
    app.dependency_overrides.clear()


async def test_symbols_serializes_camel_case_fields_in_service_order(
    client: AsyncClient,
) -> None:
    app.dependency_overrides[get_symbol_service] = lambda: StubSymbolService(
        [
            SupportedSymbol(
                symbol="BTC/USD",
                asset_class="CRYPTO",
                provider="TWELVE_DATA",
                provider_symbol="BTC/USD",
                enabled=True,
                price_display_decimals=2,
            ),
            SupportedSymbol(
                symbol="ETH/USD",
                asset_class="CRYPTO",
                provider="TWELVE_DATA",
                provider_symbol="ETH/USD",
                enabled=True,
                price_display_decimals=2,
            ),
            SupportedSymbol(
                symbol="SPX",
                asset_class="STOCK_INDEX",
                provider="YFINANCE",
                provider_symbol="^GSPC",
                enabled=True,
                price_display_decimals=2,
            ),
            SupportedSymbol(
                symbol="XAU/USD",
                asset_class="COMMODITY",
                provider="TWELVE_DATA",
                provider_symbol="XAU/USD",
                enabled=True,
                price_display_decimals=2,
            ),
        ]
    )

    response = await client.get("/v1/symbols")

    assert response.status_code == 200
    assert response.json() == {
        "symbols": [
            {
                "symbol": "BTC/USD",
                "assetClass": "CRYPTO",
                "provider": "TWELVE_DATA",
                "providerSymbol": "BTC/USD",
                "enabled": True,
                "priceDisplayDecimals": 2,
            },
            {
                "symbol": "ETH/USD",
                "assetClass": "CRYPTO",
                "provider": "TWELVE_DATA",
                "providerSymbol": "ETH/USD",
                "enabled": True,
                "priceDisplayDecimals": 2,
            },
            {
                "symbol": "SPX",
                "assetClass": "STOCK_INDEX",
                "provider": "YFINANCE",
                "providerSymbol": "^GSPC",
                "enabled": True,
                "priceDisplayDecimals": 2,
            },
            {
                "symbol": "XAU/USD",
                "assetClass": "COMMODITY",
                "provider": "TWELVE_DATA",
                "providerSymbol": "XAU/USD",
                "enabled": True,
                "priceDisplayDecimals": 2,
            },
        ]
    }


async def test_default_binance_tick_uses_exchange_filter_and_caches_by_instrument(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = Mock()
    response = ExchangeInfoResponse.from_dict(
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.00500000"}],
                }
            ]
        }
    )
    sdk.exchange_info.return_value.data.return_value = response
    monkeypatch.setattr(
        "app.providers.binance_spot._build_binance_spot_rest_client", lambda *_: sdk
    )
    monkeypatch.setattr(
        app.state, "binance_tick_sizes", BinanceTickSizes("unused", 1), raising=False
    )
    app.dependency_overrides[get_symbol_service] = lambda: StubSymbolService(
        [
            SupportedSymbol("BTC/USDT", "CRYPTO", "BINANCE_SPOT", "BTCUSDT", True, 2),
            SupportedSymbol("ETH/USDT", "CRYPTO", "BINANCE_SPOT", "ETHUSDT", True, 2),
        ]
    )
    for _ in range(2):
        rows = (await client.get("/v1/symbols")).json()["symbols"]
        assert rows[0]["tickSize"] == "0.00500000"
        assert "tickSize" not in rows[1]
    assert sdk.exchange_info.call_count == 2


async def test_symbols_returns_empty_list(client: AsyncClient) -> None:
    app.dependency_overrides[get_symbol_service] = lambda: StubSymbolService()

    response = await client.get("/v1/symbols")

    assert response.status_code == 200
    assert response.json() == {"symbols": []}


async def test_symbols_sanitizes_database_errors(client: AsyncClient) -> None:
    app.dependency_overrides[get_symbol_service] = lambda: StubSymbolService(
        error=DatabaseUnavailableError("postgresql://secret@database")
    )

    response = await client.get("/v1/symbols")

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "DATABASE_UNAVAILABLE",
            "message": "The requested database-backed capability is temporarily unavailable.",
            "details": None,
        }
    }
    assert "secret" not in response.text


async def test_symbols_returns_503_without_database_configuration(
    client: AsyncClient,
) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(database_url=None)

    response = await client.get("/v1/symbols")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"


async def test_health_remains_available_without_database_configuration(
    client: AsyncClient,
) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(database_url=None)

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "UP"
