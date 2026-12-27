import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from app.core.cronjob import Cronjob
from app.core.observability import log_event
from app.domain.economic_calendar import (
    CalendarBatch,
    EconomicCalendarProvider,
    EconomicCalendarRepository,
)

CALENDAR_TYPES = ("FOREX",)
LOOKBACK_DAYS = 2
LOOKAHEAD_DAYS = 7

logger = logging.getLogger(__name__)


class EconomicCalendarRefreshService:
    def __init__(
        self,
        provider: EconomicCalendarProvider,
        repository: EconomicCalendarRepository,
        *,
        lookahead_days: int = LOOKAHEAD_DAYS,
        provider_name: str = "MT5_CALENDAR",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.last_snapshot_start: datetime | None = None
        self._lookahead_days = lookahead_days
        self._provider_name = provider_name
        self._lock = asyncio.Lock()
        self._provider = provider
        self._repository = repository
        self._clock = clock or (lambda: datetime.now(UTC))

    async def refresh(self, *, wait: bool = False) -> None:
        if not wait and self._lock.locked():
            return
        async with self._lock:
            await self._sync()

    async def _sync(self) -> None:
        started = time.perf_counter()
        now = self._clock().astimezone(UTC)
        today = now.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        start = today - timedelta(days=LOOKBACK_DAYS)
        end = today + timedelta(days=self._lookahead_days)
        # A durable in-flight marker makes a crash fail closed. The successful
        # checkpoint is committed by upsert_events in the same transaction as the rows.
        attempt = (
            await self._repository.start_refresh()
            if self._provider_name == "FINANCE_CALENDAR"
            else None
        )
        try:
            for calendar_type in CALENDAR_TYPES:
                events = await self._provider.fetch_events(calendar_type, start, end)
                if attempt is not None:
                    if not isinstance(events, CalendarBatch):
                        raise ValueError("Missing calendar traversal evidence")
                    events.attempt = attempt
                    events.window = (start, end)
                await self._repository.upsert_events(events)
        except Exception:
            if attempt is not None:
                await self._repository.fail_refresh(attempt)
            raise
        self.last_snapshot_start = now
        log_event(
            logger,
            logging.INFO,
            "economic_calendar_refresh_completed",
            operation="economic_calendar.refresh",
            provider=self._provider_name,
            provider_rows=len(events),
            latency_ms=round((time.perf_counter() - started) * 1000, 3),
        )


class CalendarChangeProbe(Cronjob):
    def __init__(
        self,
        service: EconomicCalendarRefreshService,
        changed: Callable[[datetime], Awaitable[bool]],
        interval_seconds: int,
    ) -> None:
        super().__init__(name="economic-calendar-changes", interval_seconds=interval_seconds)
        self.service = service
        self.changed = changed

    async def run_once(self) -> None:
        # No cursor is consumed here. Re-read the entire window on a positive probe.
        previous = self.service.last_snapshot_start
        if previous is None:
            await self.service.refresh()
            return
        since = max(previous, datetime.now(UTC) - timedelta(days=1))
        if await self.changed(since) and previous == self.service.last_snapshot_start:
            await self.service.refresh()


class EconomicCalendarFetchCronjob(Cronjob):
    def __init__(
        self,
        service: EconomicCalendarRefreshService,
        *,
        interval_seconds: float,
    ) -> None:
        super().__init__(
            name="economic-calendar-refresh",
            interval_seconds=interval_seconds,
            run_on_start=True,
        )
        self._service = service

    async def run_once(self) -> None:
        await self._service.refresh()
