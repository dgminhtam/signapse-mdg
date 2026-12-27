from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class EconomicCalendarEvent:
    calendar_type: str
    external_event_id: str
    name: str
    currency: str | None
    impact: str | None
    scheduled_at: datetime
    actual: str | None
    forecast: str | None
    previous: str | None
    revision: str | None
    actual_better_worse: str | None
    revision_better_worse: str | None
    description: str | None
    news_url: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    last_changed_at: datetime
    first_actual_seen_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class EconomicCalendarFetchedEvent:
    calendar_type: str
    external_event_id: str
    name: str
    currency: str | None
    impact: str | None
    scheduled_at: datetime
    actual: str | None
    forecast: str | None
    previous: str | None
    revision: str | None
    actual_better_worse: str | None
    revision_better_worse: str | None
    description: str | None = None
    news_url: str | None = None
    provenance: dict[str, object] | None = None
    actual_observed_at: datetime | None = None


class CalendarBatch(list[EconomicCalendarFetchedEvent]):
    """One traversal, including evidence which cannot be stored as scheduled events."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled_ids: set[str] = set()
        self.uncertain = False
        self.window: tuple[datetime, datetime] | None = None
        self.attempt: datetime | None = None


@dataclass(frozen=True, slots=True)
class EconomicCalendarEnrichmentCandidate:
    calendar_type: str
    external_event_id: str


@dataclass(frozen=True, slots=True)
class EconomicCalendarEnrichment:
    calendar_type: str
    external_event_id: str
    description: str | None
    news_url: str | None


@dataclass(frozen=True, slots=True)
class EconomicCalendarRequest:
    start: datetime
    end: datetime
    types: tuple[str, ...]
    currencies: tuple[str, ...]
    impact: tuple[str, ...]
    limit: int


@dataclass(frozen=True, slots=True)
class EconomicCalendarResult:
    start: datetime
    end: datetime
    events: list[EconomicCalendarEvent]


@dataclass(frozen=True, slots=True)
class CalendarLifecycleChange:
    change_id: int
    key: str
    event: EconomicCalendarEvent | None


class EconomicCalendarRepository(Protocol):
    async def lifecycle_changes(
        self, after: int, limit: int
    ) -> tuple[list[CalendarLifecycleChange], int, bool]: ...

    async def start_refresh(self) -> datetime: ...

    async def fail_refresh(self, attempt: datetime) -> None: ...

    async def changes(
        self, after: int, limit: int
    ) -> tuple[list[EconomicCalendarEvent], int, bool]: ...

    async def list_events(
        self,
        request: EconomicCalendarRequest,
    ) -> list[EconomicCalendarEvent]: ...

    async def upsert_events(self, events: list[EconomicCalendarFetchedEvent]) -> None: ...

    async def claim_enrichment_candidates(
        self,
        start: datetime,
        end: datetime,
        attempted_at: datetime,
    ) -> list[EconomicCalendarEnrichmentCandidate]: ...

    async def update_enrichments(
        self,
        enrichments: list[EconomicCalendarEnrichment],
    ) -> None: ...


class EconomicCalendarProvider(Protocol):
    async def fetch_events(
        self,
        calendar_type: str,
        start: datetime,
        end: datetime,
    ) -> list[EconomicCalendarFetchedEvent]: ...
