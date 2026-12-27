from datetime import UTC, datetime, timedelta

import pytest

from app.api.routes_calendar_coverage import coverage_response
from app.core.config import Settings
from app.db.models import CalendarCoverageModel
from tests.unit.test_finance_calendar import end, page, pending, provider, start


def test_coverage_expires_at_exact_threshold_and_cannot_renew_from_failure():
    now = datetime(2026, 12, 10, 10, tzinfo=UTC)
    state = CalendarCoverageModel(
        provider="finance_calendar",
        last_attempt_status="SUCCESS",
        last_attempt_at=now - timedelta(seconds=2),
        last_successful_sync_at=now,
        window_start=start,
        window_end=end,
        as_of_cursor=42,
    )
    threshold = Settings(_env_file=None).economic_calendar_stale_after_seconds
    assert threshold == 1807
    deadline = now + timedelta(seconds=threshold)
    assert coverage_response(state, threshold, deadline - timedelta(microseconds=1)).fresh
    stale = coverage_response(state, threshold, deadline)
    assert not stale.fresh and stale.complete
    assert not coverage_response(state, threshold, now - timedelta(seconds=1)).fresh
    for status in ("IN_PROGRESS", "INCOMPLETE", "FAILED"):
        state.last_attempt_at = now + timedelta(seconds=900)
        state.last_attempt_status = status
        failed = coverage_response(state, threshold, state.last_attempt_at)
        assert not failed.fresh and not failed.complete
        assert failed.fresh_until == stale.fresh_until == "2026-12-10T10:30:07Z"
    assert coverage_response(state, 100, now).stale_after_seconds == 100


@pytest.mark.parametrize(
    "values", [{"release_at_utc": None}, {"time_precision": "month"}, {"data_stale": True}]
)
async def test_uncertain_observation_prevents_certification(values):
    rows = [pending, dict(pending, id="other", **values)]
    batch = await provider(lambda _: page(rows, 2)).fetch_events("FOREX", start, end)
    assert batch.uncertain and not batch.cancelled_ids


async def test_out_of_scope_category_does_not_invalidate_coverage():
    other = dict(pending, id="other", category="other", release_at_utc=None)
    batch = await provider(lambda _: page([pending, other], 2)).fetch_events("FOREX", start, end)
    assert not batch.uncertain and len(batch) == 1
