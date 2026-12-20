"""Recovery across an upstream loss which a disconnected BE never observed."""

import asyncio
from functools import partial

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import get_settings
from app.main import create_app
from scripts.monitoring_p2 import apply_action


async def test_replay_carries_discontinuity_and_fences_aggregate_interest(
    database_engine, monkeypatch
):
    drive = partial(apply_action, database_engine)
    token = "x" * 40
    monkeypatch.setenv("MONITORING_TOKEN", token)
    get_settings.cache_clear()
    factory = async_sessionmaker(database_engine)
    await drive("init", True)
    async with AsyncClient(
        transport=ASGITransport(app=create_app()),
        base_url="http://test/v1/monitoring/",
        headers={"Authorization": "Bearer " + token},
    ) as http:
        contract = (await http.get("http://test/openapi.json")).json()
        put = contract["paths"]["/v1/monitoring/interest"]["put"]
        assert {item["name"] for item in put["parameters"] if item["required"]} == {
            "generation",
            "ownerEpoch",
            "revision",
            "enabled",
        }
        observation = contract["components"]["schemas"]["Observation"]
        assert "continuityGap" in observation["required"]
        assert (await http.put("interest?enabled=true&revision=0")).status_code == 422
        path = "interest?generation=1&ownerEpoch=5&enabled=true&revision=0"
        replies = await asyncio.gather(http.put(path), http.put(path))
        assert sorted(r.status_code for r in replies) == [200, 409]
        stale = "interest?generation=1&ownerEpoch=4&enabled=false&revision=1"
        assert (await http.put(stale)).status_code == 409
        page = (await http.get("replay?generation=1&after=0&head=4")).json()
        assert page["ownerEpoch"] == 5 and page["interested"] and page["gap"] is None
        assert [e["baseline"] for e in page["events"]] == [True, True, True, False]
        assert [e["continuityGap"] for e in page["events"]] == [None] * 4
        # BE goes away. The gap disappears from current state before BE reconnects.
        await drive("gap", True)
        await drive("enter", True)
        await drive("leave", True)
        replay = "replay?generation=1&after=4&head=6"
        page = (await http.get(replay)).json()
        assert page["gap"] is None
        assert [(e["seq"], e["bid"], e["continuityGap"]) for e in page["events"]] == [
            (5, "101", "TRANSPORT"),
            (6, "99", None),
        ]
        assert (await http.get(replay + "&limit=1")).json()["events"] == page["events"][:1]
        await drive("history", True)
        assert (await http.get("head")).json()["gap"] == "HISTORY_CHANGED"
        await drive("generation", True)
        assert (await http.put(path)).status_code == 409
        assert (await http.put(path.replace("generation=1", "generation=2"))).status_code == 200
        async with factory() as db:
            assert await db.scalar(text("SELECT gap FROM monitor_stream WHERE generation=1")) == (
                "HISTORY_CHANGED"
            )
    get_settings.cache_clear()
