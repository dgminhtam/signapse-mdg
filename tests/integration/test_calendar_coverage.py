import secrets

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.routes_economic_calendar import get_economic_calendar_repository
from app.core.config import Settings, get_settings
from app.db.repositories import PostgresEconomicCalendarRepository
from app.db.session import get_session_factory
from app.domain.errors import ProviderUnavailableError
from app.main import create_app
from app.services.economic_calendar_refresh import EconomicCalendarRefreshService
from tests.unit.test_finance_calendar import end, page, pending, provider, start

pytestmark = pytest.mark.integration


async def test_evidence_tracks_snapshot_missing_keys_failure_and_recovery(database_engine):
    sessions = async_sessionmaker(database_engine)
    repo = PostgresEconomicCalendarRepository(sessions, provider="finance_calendar")
    app = create_app()
    settings = Settings(
        economic_calendar_provider="finance_calendar", finance_calendar_api_key=secrets.token_hex()
    )
    app.dependency_overrides[get_session_factory] = lambda: sessions
    app.dependency_overrides[get_economic_calendar_repository] = lambda: repo
    app.dependency_overrides[get_settings] = lambda: settings
    second = dict(pending, id="second")
    changed = dict(pending, id="unverified-new-id")
    responses = iter(
        [
            page([pending, second], 2),
            page([pending, changed], 2),
            page([dict(pending, actual="111")], 2),
            httpx.Response(403),
            page([pending, changed, dict(second, release_at_utc=None, status="cancelled")], 3),
        ]
    )

    def service():
        return EconomicCalendarRefreshService(
            provider(lambda _: next(responses)),
            repo,
            clock=lambda: start.replace(day=10),
            provider_name="FINANCE_CALENDAR",
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/v1/economic-calendar/"
    ) as client:

        async def read(status):
            response = await client.get("coverage")
            assert response.status_code == 200
            body = response.json()
            assert body["lastAttemptStatus"] == status
            assert body["complete"] == body["fresh"] == (status == "SUCCESS")
            events = (await client.get("lifecycle/changes")).json()
            assert body["asOfCursor"] == events["cursor"]
            return body

        unknown = await read("UNKNOWN")
        assert unknown["from"] is unknown["to"] is unknown["lastSuccessfulSyncAt"] is None
        await service().refresh()
        good = await read("SUCCESS")
        assert good["from"] == "2026-12-08T00:00:00Z"
        assert good["to"] == "2026-12-17T00:00:00Z"
        empty = await client.get(
            "",
            params={"from": start.isoformat(), "to": end.isoformat(), "currencies": "EUR"},
            follow_redirects=True,
        )
        assert empty.json()["events"] == []
        await service().refresh()
        incomplete = await read("INCOMPLETE")
        assert incomplete["lastSuccessfulSyncAt"] == good["lastSuccessfulSyncAt"]
        assert incomplete["asOfCursor"] > good["asOfCursor"]
        with pytest.raises(ProviderUnavailableError):
            await service().refresh()
        failed = await read("FAILED")
        assert failed["freshUntil"] == good["freshUntil"]
        assert failed["asOfCursor"] == incomplete["asOfCursor"]
        await service().refresh()
        restored = await read("SUCCESS")
        assert restored["asOfCursor"] > incomplete["asOfCursor"]
        changes = (
            await client.get("lifecycle/changes", params={"after": incomplete["asOfCursor"]})
        ).json()["changes"]
        assert [item["operation"] for item in changes] == ["CANCELLED"]
        assert changes[0]["key"] == "FOREX:fc:second"
        # Simulate a crashed worker and an out-of-order older response.
        old = await repo.start_refresh()
        await read("IN_PROGRESS")
        newer = await repo.start_refresh()
        batch = await provider(lambda _: page([pending], 1)).fetch_events("FOREX", start, end)
        batch.window, batch.attempt = (start, end), old
        with pytest.raises(ValueError, match="Superseded"):
            await repo.upsert_events(batch)
        await repo.fail_refresh(old)
        await read("IN_PROGRESS")
        await repo.fail_refresh(newer)
        await read("FAILED")
