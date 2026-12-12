import argparse
import secrets
from dataclasses import replace
from datetime import date

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.db.models import EconomicCalendarEventModel
from app.db.repositories import PostgresEconomicCalendarRepository
from app.db.session import get_session_factory
from app.domain.errors import ProviderUnavailableError
from app.main import create_app
from app.providers.finance_calendar import normalize_event
from app.services.economic_calendar_refresh import EconomicCalendarRefreshService
from scripts.finance_calendar_report import report
from tests.unit.test_finance_calendar import end, page, pending, provider, start

pytestmark = pytest.mark.integration


async def test_switch_and_refresh(database_engine, monkeypatch, tmp_path):
    sessions = async_sessionmaker(database_engine)
    repo = PostgresEconomicCalendarRepository(sessions)
    seed = normalize_event(pending, {}, start)
    await repo.upsert_events([replace(seed, external_event_id="mt5:7", provenance=None)])
    app = create_app()
    app.dependency_overrides[get_session_factory] = lambda: sessions
    monkeypatch.setenv("FINANCE_CALENDAR_API_KEY", secrets.token_hex())

    async def read(name):
        monkeypatch.setenv("ECONOMIC_CALENDAR_PROVIDER", name)
        get_settings.cache_clear()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/v1/economic-calendar", params={"from": start.isoformat(), "to": end.isoformat()}
            )
        assert response.status_code == 200
        return response.json()["events"]

    updated = dict(
        pending,
        actual="0",
        prior="2",
        consensus="-1",
        release_at_utc="2026-12-11T13:30:00Z",
        source_license={"credit": "publisher"},
    )
    partial = dict(updated, id="partial")
    responses = iter(
        [
            page(
                [
                    pending,
                    dict(
                        pending,
                        id="ons-91e094466c138aed4241",
                        source_url="https://www.ons.gov.uk/releases/"
                        "uklabourmarketstatisticsquarterlyqualityassessmentdecember2026",
                    ),
                ],
                2,
            ),
            page([updated], 1),
            page([updated], 1),
            page([dict(updated, actual=None, prior=None, consensus=None)], 1),
            page([partial], 2),
            httpx.Response(403),
        ]
    )
    service = EconomicCalendarRefreshService(
        provider(lambda _: next(responses)),
        repo,
        clock=lambda: start.replace(day=10),
        provider_name="FINANCE_CALENDAR",
    )
    await service.refresh()
    (first,) = await read("finance_calendar")
    assert first["actual"] is None
    await service.refresh()
    (released,) = await read("finance_calendar")
    for _ in range(2):
        await service.refresh()
    with pytest.raises(ProviderUnavailableError):
        await service.refresh()
    (final,) = await read("finance_calendar")
    assert first["key"] == final["key"] == "FOREX:fc:" + pending["id"]
    assert first["scheduledAt"] != final["scheduledAt"]
    assert final["actual"] == "0% y/y" and final["forecast"] == "-1% y/y"
    assert final["previous"] == "2% y/y" and final["revision"] is None
    assert released["lastChangedAt"] == final["lastChangedAt"]
    assert final.keys() == first.keys() and "provenance" not in final
    async with sessions() as session:
        row = await session.scalar(
            select(EconomicCalendarEventModel).where(
                EconomicCalendarEventModel.external_event_id == seed.external_event_id
            )
        )
        assert row.first_actual_seen_at <= row.last_changed_at
        assert row.provenance["source_license"]["credit"] == "publisher"
    expected = tmp_path / "expected"
    expected.write_text("fc:missing")
    logs = tmp_path / "logs"
    logs.write_text(
        '{"timestamp":"2026-12-10T00:00:00Z","event":"finance_calendar_request","upstream_status":429}\n'
    )
    result = await report(
        argparse.Namespace(
            start=date(2026, 12, 1),
            end=date(2027, 1, 1),
            expected=expected,
            logs=logs,
            series=["us-cpi"],
        )
    )
    assert result["missing_expected"] == ["fc:missing"]
    assert result["traffic"]["transport_http_error_ratio"] == 1
    assert result["events"][0]["observed_seconds"] is not None
    (original,) = await read("mt5")
    assert original["key"] == "FOREX:mt5:7"
    get_settings.cache_clear()
