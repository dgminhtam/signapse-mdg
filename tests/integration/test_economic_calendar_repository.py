from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.db.repositories import PostgresEconomicCalendarRepository
from app.domain.economic_calendar import EconomicCalendarEnrichment, EconomicCalendarFetchedEvent
from app.services.economic_calendar import parse_economic_calendar_request

pytestmark = pytest.mark.integration


async def test_economic_calendar_repository_filters_orders_and_limits(
    database_engine: AsyncEngine,
) -> None:
    async with database_engine.begin() as connection:
        await _insert_event(
            connection,
            "FOREX",
            "2",
            "USD",
            "HIGH",
            datetime(2026, 7, 2, tzinfo=UTC),
        )
        await _insert_event(
            connection,
            "METALS",
            "1",
            "XAU",
            "HIGH",
            datetime(2026, 7, 1, tzinfo=UTC),
        )
        await _insert_event(
            connection,
            "FOREX",
            "1",
            "EUR",
            "LOW",
            datetime(2026, 7, 1, tzinfo=UTC),
        )
        await _insert_event(
            connection,
            "CRYPTO",
            "9",
            "BTC",
            "HIGH",
            datetime(2026, 7, 9, tzinfo=UTC),
        )

    repository = PostgresEconomicCalendarRepository(async_sessionmaker(database_engine))
    request = parse_economic_calendar_request(
        "2026-07-01T00:00:00Z",
        "2026-07-08T00:00:00Z",
        raw_types="FOREX,METALS",
        raw_impact="HIGH",
        raw_limit="2",
    )

    events = await repository.list_events(request)

    assert [(event.calendar_type, event.external_event_id) for event in events] == [
        ("METALS", "1"),
        ("FOREX", "2"),
    ]


async def test_economic_calendar_repository_upsert_preserves_lifecycle_timestamps(
    database_engine: AsyncEngine,
) -> None:
    repository = PostgresEconomicCalendarRepository(async_sessionmaker(database_engine))
    event = EconomicCalendarFetchedEvent(
        calendar_type="FOREX",
        external_event_id="123",
        name="Event",
        currency="USD",
        impact="high",
        scheduled_at=datetime(2026, 7, 1, 12, tzinfo=UTC),
        actual=None,
        forecast="100K",
        previous="90K",
        revision=None,
        actual_better_worse=None,
        revision_better_worse=None,
        description="Initial description",
        news_url="https://www.forexfactory.com/news/123/hit",
    )

    await repository.upsert_events([event])
    async with database_engine.begin() as connection:
        await connection.execute(
            text(
                """
                UPDATE economic_calendar_events
                SET last_seen_at = '2026-01-01T00:00:00Z',
                    last_changed_at = '2026-01-02T00:00:00Z'
                WHERE calendar_type = 'FOREX' AND external_event_id = '123'
                """
            )
        )

    await repository.upsert_events([replace(event, description=None, news_url=None)])
    unchanged = await _get_lifecycle(database_engine)

    await repository.upsert_events([replace(event, description="Updated description")])
    changed = await _get_lifecycle(database_engine)

    assert unchanged["first_seen_at"] == changed["first_seen_at"]
    assert unchanged["last_seen_at"] > datetime(2026, 1, 1, tzinfo=UTC)
    assert unchanged["last_changed_at"] == datetime(2026, 1, 2, tzinfo=UTC)
    assert changed["last_changed_at"] > unchanged["last_changed_at"]

    request = parse_economic_calendar_request(
        "2026-07-01T00:00:00Z",
        "2026-07-02T00:00:00Z",
    )
    [stored] = await repository.list_events(request)
    assert stored.description == "Updated description"
    assert stored.news_url == "https://www.forexfactory.com/news/123/hit"


async def test_economic_calendar_repository_throttles_daily_enrichment_candidates(
    database_engine: AsyncEngine,
) -> None:
    repository = PostgresEconomicCalendarRepository(async_sessionmaker(database_engine))
    incomplete = EconomicCalendarFetchedEvent(
        calendar_type="FOREX",
        external_event_id="123",
        name="Incomplete",
        currency="USD",
        impact="high",
        scheduled_at=datetime(2026, 7, 10, 12, tzinfo=UTC),
        actual=None,
        forecast=None,
        previous=None,
        revision=None,
        actual_better_worse=None,
        revision_better_worse=None,
    )
    complete = replace(
        incomplete,
        external_event_id="124",
        name="Complete",
        description="Description",
        news_url="https://www.forexfactory.com/news/124/hit",
    )
    await repository.upsert_events([incomplete, complete])

    start = datetime(2026, 7, 8, tzinfo=UTC)
    end = datetime(2026, 7, 17, tzinfo=UTC)
    first_attempt = datetime(2026, 7, 10, 15, tzinfo=UTC)
    first = await repository.claim_enrichment_candidates(start, end, first_attempt)
    same_day = await repository.claim_enrichment_candidates(
        start,
        end,
        datetime(2026, 7, 10, 23, tzinfo=UTC),
    )
    await repository.update_enrichments(
        [
            EconomicCalendarEnrichment(
                calendar_type="FOREX",
                external_event_id="123",
                description="Fetched description",
                news_url=None,
            )
        ]
    )
    next_day = await repository.claim_enrichment_candidates(
        start,
        end,
        datetime(2026, 7, 11, 1, tzinfo=UTC),
    )

    assert [(item.calendar_type, item.external_event_id) for item in first] == [("FOREX", "123")]
    assert same_day == []
    assert [(item.calendar_type, item.external_event_id) for item in next_day] == [("FOREX", "123")]
    request = parse_economic_calendar_request(
        "2026-07-10T00:00:00Z",
        "2026-07-11T00:00:00Z",
    )
    stored = {event.external_event_id: event for event in await repository.list_events(request)}
    assert stored["123"].description == "Fetched description"
    assert stored["123"].news_url is None


async def _get_lifecycle(database_engine: AsyncEngine) -> dict[str, datetime]:
    async with database_engine.connect() as connection:
        row = (
            await connection.execute(
                text(
                    """
                    SELECT first_seen_at, last_seen_at, last_changed_at
                    FROM economic_calendar_events
                    WHERE calendar_type = 'FOREX' AND external_event_id = '123'
                    """
                )
            )
        ).one()
    return {
        "first_seen_at": row.first_seen_at,
        "last_seen_at": row.last_seen_at,
        "last_changed_at": row.last_changed_at,
    }


async def _insert_event(
    connection: object,
    calendar_type: str,
    external_event_id: str,
    currency: str,
    impact: str,
    scheduled_at: datetime,
) -> None:
    await connection.execute(
        text(
            """
            INSERT INTO economic_calendar_events (
                calendar_type,
                external_event_id,
                name,
                currency,
                impact,
                scheduled_at
            )
            VALUES (
                :calendar_type,
                :external_event_id,
                'Event',
                :currency,
                :impact,
                :scheduled_at
            )
            """
        ),
        {
            "calendar_type": calendar_type,
            "external_event_id": external_event_id,
            "currency": currency,
            "impact": impact,
            "scheduled_at": scheduled_at,
        },
    )


async def test_change_cursor_covers_history_and_only_material_changes(
    database_engine: AsyncEngine,
) -> None:
    async with database_engine.begin() as connection:
        for year in (2000, 2030):
            await _insert_event(
                connection, "FOREX", str(year), "USD", "HIGH", datetime(year, 1, 1, tzinfo=UTC)
            )
    repo = PostgresEconomicCalendarRepository(async_sessionmaker(database_engine))
    first, cursor, more = await repo.changes(0, 1)
    assert more and first[0].external_event_id == "2000"
    second, cursor, more = await repo.changes(cursor, 1)
    assert not more and second[0].external_event_id == "2030"
    async with database_engine.begin() as connection:
        await connection.execute(text("UPDATE economic_calendar_events SET last_seen_at = now()"))
    assert await repo.changes(cursor, 1) == ([], cursor, False)
    async with database_engine.begin() as connection:
        await connection.execute(
            text("UPDATE economic_calendar_events SET actual='42' WHERE external_event_id='2000'")
        )
    changed, new_cursor, more = await repo.changes(cursor, 1)
    assert not more and new_cursor > cursor and [e.actual for e in changed] == ["42"]
