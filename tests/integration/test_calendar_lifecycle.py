import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.routes_economic_calendar import get_economic_calendar_repository
from app.db.models import CalendarDelivery
from app.db.repositories import PostgresEconomicCalendarRepository
from app.domain.economic_calendar import CalendarBatch
from app.main import create_app
from app.providers.finance_calendar import normalize_event
from tests.unit.test_finance_calendar import end, page, pending, provider, start

pytestmark = pytest.mark.integration
path = "/v1/economic-calendar/lifecycle/changes"


async def test_waiting_job_can_detect_reschedule_after_commit(database_engine):
    sessions = async_sessionmaker(database_engine)
    writer = PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    reader = PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    event = normalize_event(pending, {}, start)
    await writer.upsert_events([event])
    initial, cursor, _ = await reader.lifecycle_changes(0, 1)
    queued = initial[0]
    ready, committed = asyncio.Event(), asyncio.Event()

    async def recheck_pending_job():
        ready.set()
        await committed.wait()
        changes, _, more = await reader.lifecycle_changes(cursor, 1)
        assert not more
        return changes

    async with asyncio.TaskGroup() as tasks:
        job = tasks.create_task(recheck_pending_job())
        await ready.wait()
        moved = replace(event, scheduled_at=event.scheduled_at + timedelta(hours=1))
        await writer.upsert_events([moved])
        committed.set()
    (version,) = job.result()
    assert version.key == queued.key and version.change_id > queued.change_id
    assert version.event.scheduled_at == moved.scheduled_at
    assert await reader.lifecycle_changes(0, 10) == ([version], version.change_id, False)


async def test_cancel_between_pages_retry_and_reschedule(database_engine):
    sessions = async_sessionmaker(database_engine)
    notified = asyncio.Event()
    repo = PostgresEconomicCalendarRepository(
        sessions, provider="finance_calendar", notifications=notified
    )
    first = normalize_event(dict(pending, id="one"), {}, start)
    second = replace(first, external_event_id="fc:two")
    await repo.upsert_events(
        [
            replace(first, external_event_id="mt5:old", calendar_type="CRYPTO", provenance=None),
            first,
            second,
        ]
    )
    app = create_app()
    app.dependency_overrides[get_economic_calendar_repository] = lambda: (
        PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def read(after=0, limit=1):
            response = await client.get(path, params={"after": after, "limit": limit})
            assert response.status_code == 200
            return response.json()

        initial = await read()
        assert initial["hasMore"]
        old = initial["changes"][0]
        assert old["operation"] == "UPSERT"
        assert old["key"] == old["event"]["key"] == "FOREX:fc:one"
        assert old["event"]["firstActualSeenAt"] is None
        notified.clear()
        cancelled = replace(first, provenance={**first.provenance, "status": "cancelled"})
        await repo.upsert_events([cancelled])
        assert notified.is_set()
        notified.clear()
        await repo.upsert_events([cancelled, first])
        assert not notified.is_set()
        middle = await read(initial["cursor"])
        assert middle["hasMore"]
        assert middle["changes"][0]["key"] == "FOREX:fc:two"
        assert middle["changes"][0]["event"]["scheduledAt"] == old["event"]["scheduledAt"]
        final = await read(middle["cursor"])
        assert final == await read(middle["cursor"])
        assert final["cursor"] > middle["cursor"] > initial["cursor"]
        assert not final["hasMore"]
        assert final["changes"] == [
            {
                "operation": "CANCELLED",
                "key": old["key"],
                "event": None,
                "changeId": final["cursor"],
            }
        ]
        assert await read(final["cursor"]) == {
            "changes": [],
            "cursor": final["cursor"],
            "hasMore": False,
        }
        legacy = (await client.get("/v1/economic-calendar/changes")).json()
        assert {e["key"] for e in legacy["events"]} == {"FOREX:fc:two", "CRYPTO:mt5:old"}
        await repo.upsert_events(
            [replace(second, scheduled_at=second.scheduled_at + timedelta(hours=1), impact=None)]
        )
        moved = await read(final["cursor"])
        new = moved["changes"][0]
        assert new["key"] == "FOREX:fc:two"
        assert new["event"]["impact"] is None
        assert new["event"]["scheduledAt"] != old["event"]["scheduledAt"]
        assert new["changeId"] > final["cursor"]
        snapshot = await read(limit=100)
        assert snapshot["changes"] == [*final["changes"], new]
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(CalendarDelivery)) == 3


async def test_confirmed_cancel_without_time_and_stale_snapshot(database_engine):
    repo = PostgresEconomicCalendarRepository(
        async_sessionmaker(database_engine), provider="finance_calendar"
    )
    first = normalize_event(pending, {}, start)
    await repo.upsert_events([first])
    _, cursor, _ = await repo.lifecycle_changes(0, 10)
    no_time = dict(pending, status="cancelled", release_at_utc=None)
    batch = await provider(lambda _: page([no_time], 1)).fetch_events("FOREX", start, end)
    await repo.upsert_events(batch)
    assert not batch.uncertain
    changes, cancelled_cursor, _ = await repo.lifecycle_changes(cursor, 10)
    assert len(changes) == 1 and changes[0].event is None
    assert await repo.changes(0, 10) == ([], 0, False)
    stale = CalendarBatch()
    stale.append(first)
    await repo.upsert_events(stale)
    assert stale.uncertain
    unknown = CalendarBatch()
    unknown.cancelled_ids.add("fc:unknown")
    await repo.upsert_events(unknown)
    assert unknown.uncertain
    assert await repo.lifecycle_changes(cancelled_cursor, 10) == ([], cancelled_cursor, False)
