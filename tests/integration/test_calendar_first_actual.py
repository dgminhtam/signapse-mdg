from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.routes_economic_calendar import get_economic_calendar_repository
from app.db.repositories import PostgresEconomicCalendarRepository
from app.domain.errors import DatabaseUnavailableError
from app.main import create_app
from app.providers.finance_calendar import normalize_event
from tests.unit.test_finance_calendar import end, pending, start

pytestmark = pytest.mark.integration


async def test_first_actual_is_committed_once_across_restart_and_both_read_paths(database_engine):
    sessions = async_sessionmaker(database_engine)
    repo = PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    seed = normalize_event(dict(pending, actual="--"), {}, start)
    legacy = replace(seed, external_event_id="fc:legacy", actual="2%")
    await repo.upsert_events([seed, legacy])
    rows, checkpoint, _ = await repo.changes(0, 10)
    assert len(rows) == 2 and all(row.first_actual_seen_at is None for row in rows)

    observed = seed.scheduled_at + timedelta(seconds=8, microseconds=123456)
    zero = normalize_event(dict(pending, actual="0", unit="%"), {}, observed)
    with pytest.raises(DatabaseUnavailableError):
        await repo.upsert_events(
            [
                replace(zero, actual_observed_at=observed - timedelta(seconds=5)),
                replace(seed, calendar_type="INVALID"),
            ]
        )
    assert await repo.changes(checkpoint, 10) == ([], checkpoint, False)
    await repo.upsert_events([zero, replace(zero, external_event_id="fc:legacy")])
    rows, released_cursor, _ = await repo.changes(checkpoint, 10)
    assert rows[0].first_actual_seen_at == observed
    assert rows[1].first_actual_seen_at is None

    restarted = PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    retry = replace(zero, actual_observed_at=observed + timedelta(seconds=20))
    await restarted.upsert_events([retry])
    assert await restarted.changes(released_cursor, 10) == ([], released_cursor, False)
    await restarted.upsert_events([replace(retry, actual="1%", forecast="2%", revision="3%")])

    app = create_app()
    app.dependency_overrides[get_economic_calendar_repository] = lambda: restarted
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        listing = await client.get(
            "/v1/economic-calendar", params={"from": start.isoformat(), "to": end.isoformat()}
        )
        changes = await client.get("/v1/economic-calendar/changes", params={"after": checkpoint})
    assert listing.status_code == changes.status_code == 200
    for response in (listing, changes):
        events = {event["key"]: event for event in response.json()["events"]}
        revised = events["FOREX:" + zero.external_event_id]
        assert revised["actual"] == "1%"
        assert revised["firstActualSeenAt"] == observed.isoformat().replace("+00:00", "Z")
        assert events["FOREX:fc:legacy"]["firstActualSeenAt"] is None
