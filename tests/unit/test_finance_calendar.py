import asyncio
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.domain.errors import ProviderUnavailableError
from app.providers.finance_calendar import FinanceCalendarProvider, normalize_event
from app.services.economic_calendar_refresh import EconomicCalendarRefreshService

# Selected fields from https://www.financecalendar.com/wp-json/fc/v1/sample (Dec 9 snapshot).
completed, pending = json.loads(
    (Path(__file__).parents[1] / "finance_calendar_sample.json").read_text()
)
start = datetime(2026, 12, 8, tzinfo=UTC)
end = datetime(2026, 12, 17, tzinfo=UTC)


def provider(handler):
    return FinanceCalendarProvider(
        SecretStr(secrets.token_hex()),
        "https://example.test",
        1,
        transport=httpx.MockTransport(handler),
    )


def page(rows, total):
    return httpx.Response(
        200,
        json={
            "from": "2026-12-07",
            "to": "2026-12-17",
            "events": rows,
            "count": len(rows),
            "total": total,
            "attribution": {"source": "FinanceCalendar.com"},
        },
    )


async def test_one_rolling_batch_for_macro_speeches_and_crypto():
    rows = [
        dict(pending, id="fed", category="central-bank-speeches"),
        dict(
            pending,
            id="btc",
            category="crypto",
            country=None,
            assets=[{"symbol": "BTC"}],
            impact=None,
        ),
        dict(pending, id="eth", category="crypto", country=None, assets=[{"symbol": "ETH"}]),
        dict(pending, id="other", category="crypto", assets=[{"symbol": "AAVE"}]),
    ]
    calls = []

    def respond(req):
        calls.append(req)
        payload = page(rows, len(rows)).json()
        assert req.url.params["to"] == "2027-01-09"
        return httpx.Response(200, json={**payload, "to": "2027-01-09"})

    repo = AsyncMock()
    service = EconomicCalendarRefreshService(
        provider(respond),
        repo,
        clock=lambda: start.replace(day=10),
        lookahead_days=Settings().finance_calendar_lookahead_days,
    )
    await service.refresh()
    assert len(calls) == 1
    events = repo.upsert_events.await_args.args[0]
    assert [(e.calendar_type, e.currency) for e in events] == [
        ("FOREX", "USD"),
        ("CRYPTO", "BTC"),
        ("CRYPTO", "ETH"),
    ]
    assert events[1].impact is None and events[1].external_event_id == "fc:btc"


def test_configuration():
    assert Settings(economic_calendar_provider="mt5").economic_calendar_provider == "mt5"
    with pytest.raises(ValidationError, match="FINANCE_CALENDAR_API_KEY"):
        Settings(economic_calendar_provider="finance_calendar", finance_calendar_api_key=None)
    with pytest.raises(ValidationError):
        Settings(economic_calendar_provider="unknown")
    value = secrets.token_hex()
    settings = Settings(
        economic_calendar_provider="finance_calendar", finance_calendar_api_key=value
    )
    assert value not in repr(settings)


@pytest.mark.parametrize("actual", [None, "", "   ", "-", "—", "--", "N/A", "Pending", "TBD"])
def test_placeholder_actual_keeps_speech_pending(actual):
    event = normalize_event(
        dict(pending, actual=actual, category="central-bank-speeches"), {}, start
    )
    assert event.scheduled_at.hour == 13
    assert event.actual is None and event.actual_observed_at is None


@pytest.mark.parametrize("actual", [0, "0", "0%", " 0% "])
def test_zero_is_a_release(actual):
    event = normalize_event(dict(pending, actual=actual, unit="%"), {}, start)
    assert event.actual == "0%"
    assert event.actual_observed_at == start


def test_public_samples():
    old, new = [normalize_event(r, {}, start) for r in (completed, pending)]
    assert old.actual == "3.7% y/y" and old.previous == "3.4% y/y" and old.forecast is None
    assert old.provenance["actual_evidence"]["source_rights"]["attribution"]
    assert new.forecast == "3.7% y/y" and new.previous is new.actual is None
    assert old.scheduled_at.hour == 12 and new.scheduled_at.hour == 13
    assert new.external_event_id != old.external_event_id
    assert new.currency == "USD" and new.impact == "HIGH"
    assert new.news_url is new.description is new.actual_better_worse is None
    assert normalize_event(dict(pending, release_at_utc=None), {}, start) is None
    with pytest.raises(ValueError):
        normalize_event(dict(pending, release_at_utc="2026-12-10T08:30"), {}, start)


@pytest.mark.parametrize(
    ("unit", "suffix"), [("%", "%"), ("K", "K"), ("M", "M"), ("B", "B"), ("bps", " bps")]
)
def test_figures_and_revision(unit, suffix):
    event = normalize_event(
        dict(
            pending,
            unit=unit,
            actual="0",
            consensus="-1",
            observations=[
                {
                    "role": "prior",
                    "reference_period": "2026-10",
                    "publisher_reported_revisions": [
                        {
                            "reference_period": "2026-10",
                            "unit": unit,
                            "previous_value": "3",
                            "value": "2",
                        }
                    ],
                }
            ],
        ),
        {},
        start,
    )
    assert (event.actual, event.forecast, event.previous, event.revision) == tuple(
        x + suffix for x in ("0", "-1", "3", "2")
    )
    assert event.revision_better_worse is None


async def test_pagination_and_utc_bounds():
    offsets = []

    def respond(req):
        assert req.headers["X-API-Key"] not in str(req.url)
        offsets.append(req.url.params["offset"])
        offset = int(offsets[-1])
        return page(
            [
                dict(
                    pending,
                    id=str(offset),
                    release_at_utc=[
                        start.isoformat(),
                        "2026-12-10T08:30:00-05:00",
                        end.isoformat(),
                    ][offset],
                )
            ],
            3,
        )

    events = await provider(respond).fetch_events("FOREX", start, end)
    assert offsets == ["0", "1", "2"]
    assert [e.scheduled_at for e in events] == [start, datetime(2026, 12, 10, 13, 30, tzinfo=UTC)]


@pytest.mark.parametrize("status", [401, 402, 403, 429, 500, 503, 0])
async def test_failures(status, monkeypatch, caplog):
    calls = []

    def respond(req):
        calls.append(req)
        if not status:
            raise httpx.ReadTimeout("read")
        return httpx.Response(
            status,
            headers={"Retry-After": "120"} if status == 429 else {},
            text=req.headers["X-API-Key"],
        )

    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    source = provider(respond)
    with pytest.raises(ProviderUnavailableError) as exc:
        await source.fetch_events("FOREX", start, end)
    if status in (401, 402, 403, 429):
        with pytest.raises(ProviderUnavailableError):
            await source.fetch_events("FOREX", start, end)
        assert len(calls) == 1
    else:
        assert len(calls) == 3
    assert calls[0].headers["X-API-Key"] not in str(exc.value) + caplog.text


@pytest.mark.parametrize(
    "bad",
    [
        page([], 0),
        page([pending], 2),
        page([pending], 3),
        httpx.Response(200, text="invalid"),
        httpx.Response(200, json={}),
    ],
)
async def test_reject_partial_or_duplicate_page(bad):
    responses = iter([page([pending], 2), bad])
    with pytest.raises(ProviderUnavailableError):
        await provider(lambda _: next(responses)).fetch_events("FOREX", start, end)


async def test_retry_success_and_no_overlap(monkeypatch):
    attempts = []
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def respond(req):
        attempts.append(req)
        entered.set()
        await resume.wait()
        if len(attempts) == 1:
            return httpx.Response(503)
        return page([pending], 1)

    repo = AsyncMock()
    source = provider(respond)
    service = EconomicCalendarRefreshService(source, repo, clock=lambda: start.replace(day=10))
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    task = asyncio.create_task(service.refresh())
    await entered.wait()
    await service.refresh()
    resume.set()
    await task
    assert len(attempts) == 2
    repo.upsert_events.assert_awaited_once()


def test_explicit_revised_prior_does_not_invent_previous():
    event = normalize_event(
        dict(
            pending,
            prior="0",
            observations=[
                {
                    "role": "prior",
                    "source_role": "revised_prior",
                    "reference_period": "2026-10",
                    "value": "0",
                }
            ],
        ),
        {},
        start,
    )
    assert event.previous is None and event.revision == "0% y/y"
