import hmac
import secrets
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.services.calendar_push import CalendarPush


async def test_missing_verification_material_or_old_signatures_fail_closed():
    secret = SecretStr(secrets.token_hex())
    with pytest.raises(ValidationError):
        Settings(finance_calendar_webhook_secret=secret)
    push = CalendarPush(AsyncMock(), AsyncMock(), secret, secret, "https://be.invalid", AsyncMock())
    signature = hmac.digest(secret.get_secret_value().encode(), b"1000000000.{}", "sha256").hex()
    assert not await push.accept(
        "one", "result.published", "1000000000", f"t=1000000000,v1={signature}", b"{}"
    )
    push.sessions.begin.assert_not_called()


async def test_changes_probe_reads_full_window_only_when_dirty():
    from datetime import UTC, datetime

    import httpx

    from app.services.economic_calendar_refresh import CalendarChangeProbe
    from tests.unit.test_finance_calendar import provider

    totals = iter([0, 501])

    def respond(req):
        assert req.url.path == "/changes"
        assert req.url.params["limit"] == "1"
        assert "actual" in req.url.params["fields"]
        return httpx.Response(200, json={"total": next(totals)})

    refresh = AsyncMock()
    refresh.last_snapshot_start = datetime.now(UTC)
    job = CalendarChangeProbe(refresh, provider(respond).has_changes, 60)
    await job.run_once()
    refresh.refresh.assert_not_awaited()
    await job.run_once()
    refresh.refresh.assert_awaited_once()
