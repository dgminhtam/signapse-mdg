from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: str | None = None
    log_level: str = "INFO"
    source_revision: str = "unknown"
    database_pool_size: int = Field(default=5, ge=1)
    database_pool_max_overflow: int = Field(default=5, ge=0)
    database_pool_timeout_seconds: float = Field(default=5, gt=0)
    binance_rest_base_url: str = "https://api.binance.com"
    binance_ws_base_url: str = "wss://stream.binance.com:9443"
    twelvedata_api_keys: str | None = None
    twelvedata_rest_base_url: str = "https://api.twelvedata.com"
    provider_http_timeout_seconds: float = Field(default=5, gt=0)
    provider_ws_reconnect_delay_seconds: float = Field(default=5, ge=0)
    quote_cache_ttl_seconds: float = Field(default=10, ge=0)
    quote_stale_after_seconds: float = Field(default=30, gt=0)
    candle_forming_cache_ttl_seconds: float = Field(default=5, gt=0)
    max_quote_symbols: int = Field(default=10, ge=1)
    max_candles_per_request: int = Field(default=1000, ge=1, le=1000)
    max_candle_count_scan_slots: int = Field(default=10000, ge=1)
    stream_client_queue_capacity: int = Field(default=256, ge=1)
    stream_provider_queue_capacity: int = Field(default=1024, ge=1)
    stream_idle_grace_seconds: float = Field(default=5, ge=0)
    stream_freshness_check_seconds: float = Field(default=1, gt=0)
    twelvedata_ws_heartbeat_seconds: float = Field(default=15, gt=0)
    economic_calendar_provider: Literal["mt5", "finance_calendar"] = "mt5"
    finance_calendar_api_key: SecretStr | None = Field(default=None, repr=False)
    finance_calendar_base_url: str = "https://www.financecalendar.com/wp-json/fc/v1"

    finance_calendar_webhook_secret: SecretStr | None = Field(default=None, repr=False)
    mdg_calendar_notification_secret: SecretStr | None = Field(default=None, repr=False)
    calendar_notification_url: str = "http://api:8484/webhooks/mdg-calendar"

    @model_validator(mode="after")
    def validate_calendar(self) -> Self:
        if self.finance_calendar_webhook_secret or self.mdg_calendar_notification_secret:
            if not (
                self.finance_calendar_webhook_secret
                and self.mdg_calendar_notification_secret
                and len(self.mdg_calendar_notification_secret.get_secret_value()) >= 32
                and self.economic_calendar_provider == "finance_calendar"
                and self.database_url
                and self.economic_calendar_poll_seconds > 0
            ):
                raise ValueError(
                    "Calendar push requires both secrets, Finance Calendar, DB and polling"
                )
            target = AnyHttpUrl(self.calendar_notification_url)
            if target.username or target.password or target.query or target.fragment:
                raise ValueError("Invalid calendar notification URL")
        if self.economic_calendar_provider == "finance_calendar":
            key = self.finance_calendar_api_key
            if not key or not key.get_secret_value().strip():
                raise ValueError("FINANCE_CALENDAR_API_KEY required for finance_calendar")
            if not all(33 <= ord(c) <= 126 for c in key.get_secret_value().strip()):
                raise ValueError("Invalid FINANCE_CALENDAR_API_KEY format")
            url = AnyHttpUrl(self.finance_calendar_base_url)
            if url.scheme != "https" or url.username or url.password or url.query or url.fragment:
                raise ValueError("FINANCE_CALENDAR_BASE_URL requires a clean HTTPS URL")
        return self

    finance_calendar_change_probe_seconds: int = Field(default=60, ge=0)
    finance_calendar_lookahead_days: int = Field(default=30, ge=1, le=89)
    economic_calendar_poll_seconds: float = Field(default=300, ge=0)
    binance_monitoring_enabled: bool = False
    monitoring_token: SecretStr | None = Field(default=None, min_length=32, repr=False)
    mt5_enabled: bool = False
    mt5_tcp_host: str = "0.0.0.0"
    mt5_tcp_port: int = Field(default=9001, ge=1, le=65535)
    mt5_calendar_tcp_port: int = Field(default=9002, ge=1, le=65535)
    mt5_calendar_timeout_seconds: float = Field(default=60, gt=0)
    mt5_token_file: Path | None = None
    mt5_request_timeout_seconds: float = Field(default=15, gt=0)

    def twelvedata_effective_api_keys(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                key.strip() for key in (self.twelvedata_api_keys or "").split(",") if key.strip()
            )
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
