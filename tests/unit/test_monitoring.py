import json
from pathlib import Path

import pytest

from app.domain.monitoring import Gap, Tick, reconcile

TRACE = json.loads(Path("docs/fixtures/monitoring-v1.json").read_text())


def rows(page):
    return [Tick.model_validate(t) for t in page]


def test_overlap_and_lost_ack():
    committed = []
    for page, head in zip(TRACE["pages"], TRACE["heads"], strict=True):
        anchor = [t for t in committed if t.ms == committed[-1].ms]
        committed.extend(reconcile(anchor, rows(page), 1, 1, True))
        assert len(committed) == head
    assert committed == rows(TRACE["expected"])


@pytest.mark.parametrize("reason", ["PARTIAL", "GENERATION", "ANCHOR", "CONFLICT", "ORDER"])
def test_gap(reason):
    group = rows(TRACE["pages"][0])
    page = rows(TRACE["pages"][1])
    if reason == "ANCHOR":
        page = page[-1:]
    if reason == "CONFLICT":
        page[1] = page[0].model_copy(update={"ordinal": 1})
    if reason == "ORDER":
        page.reverse()
    with pytest.raises(Gap, match=reason):
        reconcile(group, page, 1, 2 if reason == "GENERATION" else 1, reason != "PARTIAL")
