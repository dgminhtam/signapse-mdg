from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient

from app.api.routes_economic_calendar import get_economic_calendar_repository
from app.domain.economic_calendar import CalendarLifecycleChange
from app.main import create_app

path = "/v1/economic-calendar/lifecycle/changes"


async def test_lifecycle_cursor_validation_and_cancellation_contract():
    app = create_app()
    repo = AsyncMock()
    repo.lifecycle_changes.return_value = (
        [CalendarLifecycleChange(101, "FOREX:fc:a", None)],
        101,
        False,
    )
    app.dependency_overrides[get_economic_calendar_repository] = lambda: repo
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for query, code in (
            ("after=", "INVALID_CURSOR"),
            ("after=-1", "INVALID_CURSOR"),
            ("after=9223372036854775808", "INVALID_CURSOR"),
            ("limit=0", "INVALID_LIMIT"),
            ("limit=5001", "INVALID_LIMIT"),
        ):
            response = await client.get(f"{path}?{query}")
            assert response.status_code == 400
            assert response.json()["error"]["code"] == code
        repo.lifecycle_changes.assert_not_awaited()
        response = await client.get(f"{path}?after=2&after=+98+&limit=1")
        repo.lifecycle_changes.assert_awaited_once_with(98, 1)
        assert response.json() == {
            "changes": [
                {"operation": "CANCELLED", "changeId": 101, "key": "FOREX:fc:a", "event": None}
            ],
            "cursor": 101,
            "hasMore": False,
        }
        schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]
        items = schemas["CalendarLifecyclePage"]["properties"]["changes"]["items"]
        assert items["discriminator"]["propertyName"] == "operation"
        assert set(items["discriminator"]["mapping"]) == {"UPSERT", "CANCELLED"}
        assert schemas["CalendarCancellation"]["properties"]["event"]["type"] == "null"
        assert "event" in schemas["CalendarCancellation"]["required"]
        event = schemas["CalendarUpsert"]["properties"]["event"]
        assert event["$ref"] == "#/components/schemas/EconomicCalendarEventResponse"
