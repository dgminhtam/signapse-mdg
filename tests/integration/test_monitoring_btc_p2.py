from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.routes_monitoring import monitoring_clock
from app.core.config import get_settings
from app.main import create_app
from scripts.monitoring_btc_p2 import FIRST_ID, apply_action


async def test_same_ms_price_path_survives_overlap_and_repeat(database_engine, monkeypatch):
    token = "z" * 40
    monkeypatch.setenv("MONITORING_TOKEN", token)
    get_settings.cache_clear()
    app = create_app()
    t0 = datetime(2026, 12, 18, 9, tzinfo=UTC)
    t1 = t0 + timedelta(milliseconds=1)
    app.dependency_overrides[monitoring_clock] = lambda: lambda: t1
    with pytest.raises(ValueError, match="interest"):
        await apply_action(database_engine, "outside", t0)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test/v1/monitoring/",
        headers={"Authorization": "Bearer " + token},
    ) as http:
        url = "binance/interest?generation=1&enabled=true&ownerEpoch=1&revision=0"
        assert (await http.put(url)).status_code == 200
        with pytest.raises(ValueError, match="Seed"):
            await apply_action(database_engine, "pair", t0)
        assert await apply_action(database_engine, "outside", t0) == 1
        assert await apply_action(database_engine, "pair", t1) == 3
        path = "binance/replay?generation=1&after=0&head="
        before = (await http.get(path + "3")).json()
        assert before["gap"] is None
        assert await apply_action(database_engine, "repeat", t1) == 3
        assert await apply_action(database_engine, "pair", t1) == 5
        assert (await http.get(path + "3")).json() == before
        rows = (await http.get(path + "5")).json()["events"]
        assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5]
        assert [row["tradeId"] for row in rows] == list(range(FIRST_ID, FIRST_ID + 5))
        assert [row["last"] for row in rows] == ["99", "101", "99", "101", "99"]
        assert [row["baseline"] for row in rows] == [True, False, False, False, False]
        assert {row["ms"] for row in rows[1:]} == {int(t1.timestamp() * 1000)}
        assert (await http.get("head")).json()["head"] == 0
    get_settings.cache_clear()
