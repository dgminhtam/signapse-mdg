import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.api.routes_monitoring import STREAM, NativeBar, Observation
from app.domain.mt5_time import from_broker_wall
from scripts.monitoring_p2 import TRACE


def test_ordered_quote_and_multiframe_fixture():
    assert TRACE["version"] == 2 and TRACE["streamId"] == STREAM
    events = [Observation.model_validate_json(json.dumps(row)) for row in TRACE["events"]]
    assert [event.seq for event in events] == list(range(1, TRACE["head"] + 1))
    assert [(event.ordinal, event.bid) for event in events if event.baseline] == [
        (0, "101"),
        (1, "99"),
        (2, "99"),
    ]
    assert [event.bid for event in events if not event.baseline] == ["99", "101", "99"]
    assert events[2].ms == events[1].ms == events[0].ms < events[3].ms
    assert events[3].ask != events[2].ask
    for event in events:
        assert from_broker_wall(datetime.fromtimestamp(event.ms / 1000, UTC)) == event.eventTime
        assert event.eventTime <= event.receivedAt <= event.availableAt
    bars = [NativeBar.model_validate(row) for row in TRACE["candles"]]
    assert [(b.frame, b.changeSequence, b.revision) for b in bars] == [
        ("15m", 1, 1),
        ("1h", 1, 1),
        ("15m", 2, 2),
    ]
    assert bars[0].endExclusive == bars[1].endExclusive < events[4].eventTime
    assert [b.availableAt - b.endExclusive for b in bars] == [
        timedelta(seconds=n) for n in (1, 4, 6)
    ]


def test_synthetic_calendar_has_twenty_complete_nonoverlapping_hours():
    sessions = TRACE["calendar"]["sessions"]
    assert len(sessions) == 20
    previous = None
    count = 0
    for session in sessions:
        start = datetime.fromisoformat(session["from"])
        end = datetime.fromisoformat(session["to"])
        assert previous is None or start >= previous
        assert end - start == timedelta(minutes=5 * len(session["closes"])) == timedelta(hours=1)
        assert start.hour == 8 and end.hour == 9
        assert Decimal(session["previousClose"]) > 0
        assert all(Decimal(close) > 0 for close in session["closes"])
        count += len(session["closes"])
        previous = end
    assert count == 240
