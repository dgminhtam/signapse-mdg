"""Read-only trial report. UTC dates, exclusive end. No provider calls."""

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, date, datetime, time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings

SQL = """
SELECT external_event_id, name, currency, impact, scheduled_at, forecast, previous, actual,
       provenance->>'series_code' AS series, provenance->>'period' AS period,
       provenance->>'release_stage' AS stage, provenance->>'native_id' AS native_id,
       provenance->>'source_id' AS source_id,
       extract(epoch FROM first_actual_seen_at - scheduled_at)::float AS observed_seconds,
       first_seen_at > scheduled_at AS late_start
FROM economic_calendar_events
WHERE external_event_id LIKE 'fc:%' AND scheduled_at >= :start AND scheduled_at < :end
  AND provenance->>'excluded_reason' IS NULL
  AND provenance->>'status' IS DISTINCT FROM 'cancelled'
ORDER BY scheduled_at, external_event_id
"""


def traffic(path: Path, start: datetime, end: datetime) -> dict:
    requests = Counter()
    status = Counter()
    failed = 0
    success = None
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            try:
                item = json.loads(line)
                instant = datetime.fromisoformat(item["timestamp"]).astimezone(UTC)
            except KeyError, ValueError, TypeError:
                continue
            if not start <= instant < end:
                continue
            if item["event"] == "finance_calendar_request":
                requests[instant.date().isoformat()] += 1
                status[item["upstream_status"]] += 1
            if (
                item.get("job_name") == "economic-calendar-refresh"
                and item["event"] == "cronjob_failed"
            ):
                failed += 1
            if (
                item["event"] == "economic_calendar_refresh_completed"
                and item.get("provider") == "FINANCE_CALENDAR"
            ):
                success = max(success or instant, instant)
    total = sum(status.values())
    return {
        "attempts_by_day": requests,
        "statuses": status,
        "transport_http_error_ratio": (total - status[200]) / total if total else None,
        "calendar_failed_runs": failed,
        "last_success": success,
    }


async def report(args: argparse.Namespace) -> dict:
    start, end = (datetime.combine(d, time.min, UTC) for d in (args.start, args.end))
    url = get_settings().database_url
    if not url or start >= end:
        raise SystemExit("Require DATABASE_URL and start < end")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text(SQL), {"start": start, "end": end})).mappings().all()
    finally:
        await engine.dispose()
    counts = Counter(f"{r.currency}/{r.impact}" for r in rows)
    ids = {r.external_event_id for r in rows}
    native = Counter(
        (r.source_id, r.native_id, r.series, r.period, r.stage)
        for r in rows
        if r.native_id and r.source_id
    )
    expected = set(args.expected.read_text(encoding="utf-8-sig").split()) if args.expected else None
    high = {r.external_event_id for r in rows if r.impact == "HIGH"}
    selected = [r for r in rows if r.series in args.series and r.scheduled_at <= datetime.now(UTC)]
    return {
        "currency_impact": counts,
        "rows": len(rows),
        "duplicate_ids": len(rows) - len(ids),
        "possible_duplicate_native_ids": [[key, n] for key, n in native.items() if n > 1],
        "missing_expected": sorted(expected - ids) if expected is not None else None,
        "expected_not_high": sorted((expected & ids) - high) if expected is not None else None,
        "eligible_releases": len(selected),
        "coverage": {
            k: sum(r[k] is not None for r in selected) / len(selected) if selected else None
            for k in ("forecast", "previous", "actual")
        },
        "events": [
            {
                k: r[k]
                for k in (
                    "external_event_id",
                    "name",
                    "series",
                    "scheduled_at",
                    "impact",
                    "observed_seconds",
                    "late_start",
                )
            }
            for r in rows
        ],
        "traffic": traffic(args.logs, start, end) if args.logs else None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("--series", nargs="+", default=["us-cpi", "fomc"])
    parser.add_argument("--expected", type=Path, help="Reviewed high impact fc: IDs, one per line")
    parser.add_argument("--logs", type=Path, help="MDG JSONL, one environment")
    print(json.dumps(asyncio.run(report(parser.parse_args())), default=str, indent=2))
