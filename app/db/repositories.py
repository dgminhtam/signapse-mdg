import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import uuid4

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.observability import failure_metadata, log_event, log_failure
from app.db.models import (
    CalendarDelivery,
    EconomicCalendarEventModel,
    MarketDataCandleModel,
    SupportedSymbolModel,
    SymbolProviderMappingModel,
)
from app.domain.candles import Candle
from app.domain.economic_calendar import (
    EconomicCalendarEnrichment,
    EconomicCalendarEnrichmentCandidate,
    EconomicCalendarEvent,
    EconomicCalendarFetchedEvent,
    EconomicCalendarRequest,
)
from app.domain.errors import DatabaseUnavailableError
from app.domain.symbols import ProviderMapping, SupportedSymbol

logger = logging.getLogger(__name__)


def _raise_database_failure(
    exc: SQLAlchemyError,
    *,
    operation: str,
    write: bool,
    **fields: object,
) -> NoReturn:
    metadata = failure_metadata(exc)
    reason = "DATABASE_WRITE_FAILED" if write else "DATABASE_QUERY_FAILED"
    log_failure(
        logger,
        "database_operation_failed",
        exc,
        operation=operation,
        failure_reason=reason,
        **fields,
    )
    raise DatabaseUnavailableError(
        operation=operation,
        failure_reason=reason,
        retryable=bool(metadata["retryable"]),
    ) from exc


class PostgresSymbolRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_enabled(self) -> list[SupportedSymbol]:
        statement = (
            select(SupportedSymbolModel, SymbolProviderMappingModel)
            .outerjoin(
                SymbolProviderMappingModel,
                and_(
                    SymbolProviderMappingModel.supported_symbol_id == SupportedSymbolModel.id,
                ),
            )
            .where(SupportedSymbolModel.enabled.is_(True))
            .order_by(
                SupportedSymbolModel.symbol.asc(),
                SymbolProviderMappingModel.is_active.desc().nullslast(),
                SymbolProviderMappingModel.provider.asc().nullslast(),
            )
        )
        try:
            rows = (await self._session.execute(statement)).all()
        except SQLAlchemyError as exc:
            _raise_database_failure(exc, operation="symbols.list_enabled", write=False)

        grouped: dict[int, tuple[SupportedSymbolModel, list[SymbolProviderMappingModel]]] = {}
        for symbol, mapping in rows:
            entry = grouped.setdefault(symbol.id, (symbol, []))
            if mapping is not None:
                entry[1].append(mapping)
        return [_to_supported_symbol(symbol, mappings) for symbol, mappings in grouped.values()]


class PostgresCandleRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_enabled_symbol(
        self,
        symbol: str,
        provider: str | None = None,
    ) -> SupportedSymbol | None:
        statement = (
            select(SupportedSymbolModel, SymbolProviderMappingModel)
            .outerjoin(
                SymbolProviderMappingModel,
                and_(
                    SymbolProviderMappingModel.supported_symbol_id == SupportedSymbolModel.id,
                ),
            )
            .where(
                SupportedSymbolModel.symbol == symbol,
                SupportedSymbolModel.enabled.is_(True),
            )
        )
        try:
            async with self._session_factory() as session:
                rows = (await session.execute(statement)).all()
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="candles.get_enabled_symbol",
                write=False,
                symbol=symbol,
                provider=provider,
            )
        if not rows:
            return None
        symbol_model = rows[0][0]
        mappings = [mapping for _, mapping in rows if mapping is not None]
        resolved = _to_supported_symbol(symbol_model, mappings)
        if provider is None:
            return resolved
        selected = next(
            (mapping for mapping in resolved.mappings if mapping.provider == provider),
            None,
        )
        return None if selected is None else resolved.with_mapping(selected)

    async def list_complete(
        self,
        symbol: SupportedSymbol,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[Candle]:
        statement = (
            select(MarketDataCandleModel)
            .where(
                MarketDataCandleModel.provider == symbol.provider,
                MarketDataCandleModel.provider_symbol == symbol.provider_symbol,
                MarketDataCandleModel.timeframe == timeframe,
                MarketDataCandleModel.open_time >= start,
                MarketDataCandleModel.open_time < end,
                MarketDataCandleModel.complete.is_(True),
            )
            .order_by(MarketDataCandleModel.open_time.asc())
        )
        try:
            async with self._session_factory() as session:
                rows = (await session.scalars(statement)).all()
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="candles.list_complete",
                write=False,
                provider=symbol.provider,
                provider_symbol=symbol.provider_symbol,
                symbol=symbol.symbol,
                timeframe=timeframe,
                **{"from": start, "to": end},
            )
        return [_to_candle(row) for row in rows]

    async def upsert_complete(self, candles: list[Candle]) -> None:
        complete = [candle for candle in candles if candle.complete]
        if not complete:
            return
        try:
            async with self._session_factory.begin() as session:
                values = [
                    {
                        "symbol": candle.symbol,
                        "asset_class": candle.asset_class,
                        "provider": candle.provider,
                        "provider_symbol": candle.provider_symbol,
                        "timeframe": candle.timeframe,
                        "open_time": candle.open_time,
                        "close_time": candle.close_time,
                        "open": candle.open,
                        "high": candle.high,
                        "low": candle.low,
                        "close": candle.close,
                        "volume": candle.volume,
                        "complete": True,
                    }
                    for candle in complete
                ]
                statement = insert(MarketDataCandleModel).values(values)
                await session.execute(
                    statement.on_conflict_do_update(
                        constraint="uq_market_data_candles_identity",
                        set_={
                            "symbol": statement.excluded.symbol,
                            "asset_class": statement.excluded.asset_class,
                            "close_time": statement.excluded.close_time,
                            "open": statement.excluded.open,
                            "high": statement.excluded.high,
                            "low": statement.excluded.low,
                            "close": statement.excluded.close,
                            "volume": statement.excluded.volume,
                            "complete": True,
                            "updated_at": func.now(),
                        },
                    )
                )
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="candles.upsert_complete",
                write=True,
                count=len(complete),
            )


class PostgresEconomicCalendarRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        provider: str = "mt5",
        notifications: asyncio.Event | None = None,
    ) -> None:
        self._notifications = notifications
        self._provider = provider
        self._session_factory = session_factory

    async def list_events(
        self,
        request: EconomicCalendarRequest,
    ) -> list[EconomicCalendarEvent]:
        statement = (
            select(EconomicCalendarEventModel)
            .where(
                EconomicCalendarEventModel.scheduled_at >= request.start,
                EconomicCalendarEventModel.scheduled_at < request.end,
            )
            .order_by(
                EconomicCalendarEventModel.scheduled_at.asc(),
                EconomicCalendarEventModel.calendar_type.asc(),
                EconomicCalendarEventModel.external_event_id.asc(),
            )
            .limit(request.limit)
        )
        statement = statement.where(self._visible())
        if request.types:
            statement = statement.where(EconomicCalendarEventModel.calendar_type.in_(request.types))
        if request.currencies:
            statement = statement.where(EconomicCalendarEventModel.currency.in_(request.currencies))
        if request.impact:
            statement = statement.where(EconomicCalendarEventModel.impact.in_(request.impact))
        try:
            async with self._session_factory() as session:
                rows = (await session.scalars(statement)).all()
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="economic_calendar.list_events",
                write=False,
                **{"from": request.start, "to": request.end},
            )
        return [_to_economic_calendar_event(row) for row in rows]

    def _visible(self) -> ColumnElement[bool]:
        return self.visible_for(self._provider)

    @staticmethod
    def visible_for(provider: str) -> ColumnElement[bool]:
        model = EconomicCalendarEventModel
        finance = model.external_event_id.startswith("fc:")
        if provider == "finance_calendar":
            return and_(
                or_(model.calendar_type != "FOREX", finance),
                model.provenance["status"].astext.is_distinct_from("cancelled"),
                model.provenance["excluded_reason"].astext.is_(None),
            )
        return ~finance

    async def changes(
        self, after: int, limit: int
    ) -> tuple[list[EconomicCalendarEvent], int, bool]:
        model = EconomicCalendarEventModel
        statement = (
            select(model)
            .where(self._visible(), model.change_id > after)
            .order_by(model.change_id)
            .limit(limit + 1)
        )
        try:
            async with self._session_factory() as session:
                rows = (await session.scalars(statement)).all()
        except SQLAlchemyError as exc:
            _raise_database_failure(exc, operation="economic_calendar.changes", write=False)
        page = rows[:limit]
        return (
            [_to_economic_calendar_event(row) for row in page],
            page[-1].change_id if page else after,
            len(rows) > limit,
        )

    async def upsert_events(self, events: list[EconomicCalendarFetchedEvent]) -> None:
        if not events:
            return
        inserted = updated = 0
        try:
            async with self._session_factory.begin() as session:
                for event in events:
                    statement = insert(EconomicCalendarEventModel).values(
                        calendar_type=event.calendar_type,
                        external_event_id=event.external_event_id,
                        name=event.name,
                        currency=event.currency,
                        impact=event.impact,
                        scheduled_at=event.scheduled_at,
                        actual=event.actual,
                        forecast=event.forecast,
                        previous=event.previous,
                        revision=event.revision,
                        actual_better_worse=event.actual_better_worse,
                        revision_better_worse=event.revision_better_worse,
                        description=event.description,
                        news_url=event.news_url,
                        provenance=event.provenance,
                        first_actual_seen_at=event.actual_observed_at,
                    )
                    excluded = statement.excluded
                    model = EconomicCalendarEventModel
                    updates: dict[str, ColumnElement[Any]] = {
                        field: excluded[field]
                        for field in (
                            "name",
                            "scheduled_at",
                            "currency",
                            "impact",
                            "actual",
                            "forecast",
                            "previous",
                            "revision",
                            "actual_better_worse",
                            "revision_better_worse",
                            "description",
                            "news_url",
                        )
                    }
                    preserve = ["description", "news_url"]
                    if event.provenance is not None:
                        preserve.extend(
                            ["currency", "impact", "actual", "forecast", "previous", "revision"]
                        )
                    for field in preserve:
                        updates[field] = func.coalesce(excluded[field], getattr(model, field))
                    changed = or_(
                        *(getattr(model, k).is_distinct_from(v) for k, v in updates.items())
                    )
                    if event.provenance is not None:
                        updates["provenance"] = model.provenance.op("||")(excluded.provenance)
                        updates["first_actual_seen_at"] = func.coalesce(
                            model.first_actual_seen_at, excluded.first_actual_seen_at
                        )
                    result = await session.execute(
                        statement.on_conflict_do_update(
                            constraint="uq_economic_calendar_events_identity",
                            set_={
                                **updates,
                                "last_seen_at": func.now(),
                                "last_changed_at": case(
                                    (changed, func.now()),
                                    else_=EconomicCalendarEventModel.last_changed_at,
                                ),
                                "updated_at": func.now(),
                            },
                        ).returning(
                            model.first_seen_at == func.now(), model.last_changed_at == func.now()
                        )
                    )
                    new, changed_now = result.one()
                    inserted += int(new)
                    updated += int(changed_now and not new)
                if self._notifications is not None and (inserted or updated):
                    session.add(
                        CalendarDelivery(
                            id=uuid4().hex, kind="calendar.changed", refreshed_at=datetime.now(UTC)
                        )
                    )
            if self._notifications is not None and (inserted or updated):
                self._notifications.set()
            log_event(
                logger,
                logging.INFO,
                "economic_calendar_upsert",
                inserted_rows=inserted,
                updated_rows=updated,
                skipped_count=len(events) - inserted - updated,
                provider="FINANCE_CALENDAR" if events[0].provenance else "MT5_CALENDAR",
            )
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="economic_calendar.upsert_events",
                write=True,
                count=len(events),
            )

    async def claim_enrichment_candidates(
        self,
        start: datetime,
        end: datetime,
        attempted_at: datetime,
    ) -> list[EconomicCalendarEnrichmentCandidate]:
        day_start = attempted_at.astimezone(UTC).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        statement = (
            select(EconomicCalendarEventModel)
            .where(
                EconomicCalendarEventModel.scheduled_at >= start,
                EconomicCalendarEventModel.scheduled_at < end,
                or_(
                    EconomicCalendarEventModel.description.is_(None),
                    EconomicCalendarEventModel.news_url.is_(None),
                ),
                or_(
                    EconomicCalendarEventModel.enrichment_attempted_at.is_(None),
                    EconomicCalendarEventModel.enrichment_attempted_at < day_start,
                ),
            )
            .order_by(
                EconomicCalendarEventModel.scheduled_at.asc(),
                EconomicCalendarEventModel.calendar_type.asc(),
                EconomicCalendarEventModel.external_event_id.asc(),
            )
            .with_for_update(skip_locked=True)
        )
        try:
            async with self._session_factory.begin() as session:
                rows = (await session.scalars(statement)).all()
                candidates = [
                    EconomicCalendarEnrichmentCandidate(
                        calendar_type=row.calendar_type,
                        external_event_id=row.external_event_id,
                    )
                    for row in rows
                ]
                for row in rows:
                    row.enrichment_attempted_at = attempted_at
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="economic_calendar.claim_enrichment_candidates",
                write=True,
                **{"from": start, "to": end},
            )
        return candidates

    async def update_enrichments(
        self,
        enrichments: list[EconomicCalendarEnrichment],
    ) -> None:
        usable = [
            enrichment
            for enrichment in enrichments
            if enrichment.description is not None or enrichment.news_url is not None
        ]
        if not usable:
            return
        try:
            async with self._session_factory.begin() as session:
                for enrichment in usable:
                    values: dict[str, object] = {
                        "last_seen_at": func.now(),
                        "updated_at": func.now(),
                    }
                    changed = []
                    if enrichment.description is not None:
                        values["description"] = enrichment.description
                        changed.append(
                            EconomicCalendarEventModel.description.is_distinct_from(
                                enrichment.description
                            )
                        )
                    if enrichment.news_url is not None:
                        values["news_url"] = enrichment.news_url
                        changed.append(
                            EconomicCalendarEventModel.news_url.is_distinct_from(
                                enrichment.news_url
                            )
                        )
                    values["last_changed_at"] = case(
                        (or_(*changed), func.now()),
                        else_=EconomicCalendarEventModel.last_changed_at,
                    )
                    await session.execute(
                        update(EconomicCalendarEventModel)
                        .where(
                            EconomicCalendarEventModel.calendar_type == enrichment.calendar_type,
                            EconomicCalendarEventModel.external_event_id
                            == enrichment.external_event_id,
                        )
                        .values(**values)
                    )
        except SQLAlchemyError as exc:
            _raise_database_failure(
                exc,
                operation="economic_calendar.update_enrichments",
                write=True,
                count=len(usable),
            )


def _to_candle(row: MarketDataCandleModel) -> Candle:
    return Candle(
        symbol=row.symbol,
        asset_class=row.asset_class,
        provider=row.provider,
        provider_symbol=row.provider_symbol,
        timeframe=row.timeframe,
        open_time=row.open_time,
        close_time=row.close_time,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        volume=row.volume,
        complete=row.complete,
    )


def _to_economic_calendar_event(row: EconomicCalendarEventModel) -> EconomicCalendarEvent:
    return EconomicCalendarEvent(
        calendar_type=row.calendar_type,
        external_event_id=row.external_event_id,
        name=row.name,
        currency=row.currency,
        impact=row.impact,
        scheduled_at=row.scheduled_at,
        actual=row.actual,
        forecast=row.forecast,
        previous=row.previous,
        revision=row.revision,
        actual_better_worse=row.actual_better_worse,
        revision_better_worse=row.revision_better_worse,
        description=row.description,
        news_url=row.news_url,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        last_changed_at=row.last_changed_at,
    )


def _to_supported_symbol(
    row: SupportedSymbolModel,
    mappings: list[SymbolProviderMappingModel],
) -> SupportedSymbol:
    ordered_mappings = sorted(
        mappings,
        key=lambda mapping: (not mapping.is_active, mapping.provider),
    )
    defaults = [mapping for mapping in ordered_mappings if mapping.is_active]
    if len(defaults) != 1:
        raise DatabaseUnavailableError
    default = defaults[0]
    provider_mappings = tuple(
        ProviderMapping(
            provider=mapping.provider,
            provider_symbol=mapping.provider_symbol,
            is_default=mapping.is_active,
        )
        for mapping in ordered_mappings
    )
    return SupportedSymbol(
        symbol=row.symbol,
        asset_class=row.asset_class,
        provider=default.provider,
        provider_symbol=default.provider_symbol,
        enabled=row.enabled,
        price_display_decimals=row.price_display_decimals,
        calendar_source=row.calendar_source,
        calendar_name=row.calendar_name,
        calendar_timezone=row.calendar_timezone,
        provider_mappings=provider_mappings,
    )
