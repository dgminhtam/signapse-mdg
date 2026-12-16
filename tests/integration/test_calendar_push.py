import asyncio
import hmac
import secrets
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import CalendarDelivery
from app.db.repositories import PostgresEconomicCalendarRepository
from app.main import create_app
from app.services.calendar_push import CalendarPush
from app.services.economic_calendar_refresh import EconomicCalendarRefreshService
from tests.unit.test_finance_calendar import page, pending, provider, start

pytestmark = pytest.mark.integration


async def test_webhook_commit_replay_recovery_and_notification_retry(database_engine):
    sessions = async_sessionmaker(database_engine)
    wake = asyncio.Event()
    repo = PostgresEconomicCalendarRepository(sessions, notifications=wake)
    source = provider(lambda req: page([pending], 1))
    refresh = EconomicCalendarRefreshService(source, repo, clock=lambda: start.replace(day=10))
    secret = SecretStr(secrets.token_hex())
    callback = SecretStr(secrets.token_hex())
    attempts = []

    def receive(req):
        identifier = req.headers["X-MDG-Id"]
        timestamp = req.headers["X-MDG-Timestamp"]
        assert (
            req.headers["X-MDG-Signature"]
            == hmac.digest(
                callback.get_secret_value().encode(), f"{timestamp}.{identifier}".encode(), "sha256"
            ).hex()
        )
        attempts.append(identifier)
        return httpx.Response(503 if len(attempts) == 1 else 204)

    def worker():
        return CalendarPush(
            sessions,
            refresh,
            secret,
            callback,
            "https://be.invalid",
            wake,
            transport=httpx.MockTransport(receive),
        )

    app = create_app()
    app.state.calendar_push = worker()
    body = b'{"event": "result.published"}\n'
    stamp = str(int(time.time()))
    signature = hmac.digest(
        secret.get_secret_value().encode(), stamp.encode() + b"." + body, "sha256"
    ).hex()
    headers = {
        "X-FC-Webhook-Id": "one",
        "X-FC-Webhook-Timestamp": stamp,
        "X-FC-Webhook-Type": "result.published",
        "X-FC-Webhook-Signature": f"t={stamp},v1={signature}",
    }
    path = "/v1/webhooks/finance-calendar"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mdg"
    ) as c:
        assert (await c.post(path, content=body.strip(), headers=headers)).status_code == 401
        assert (await c.post(path, content=b"x" * 1048577, headers=headers)).status_code == 413
        for identifier in ("one", "one", "tampered"):
            headers["X-FC-Webhook-Id"] = identifier
            assert (await c.post(path, content=body, headers=headers)).status_code == 204
    # Simulate a process restart between acknowledgement and work.
    push = worker()
    assert len(await push._pending(ready=False)) == 1
    assert await push.consume()
    assert wake.is_set()
    assert len(await push._pending(ready=True)) == 1
    with pytest.raises(RuntimeError):
        await push.notify()
    assert await worker().notify()
    assert attempts[0] == attempts[1]
    assert not await push.notify()
    await refresh.refresh()
    assert not await push.notify()
    async with sessions() as session:
        records = (await session.scalars(select(CalendarDelivery))).all()
        assert len(records) == 2
        assert all(r.delivered_at for r in records)


async def test_failed_refresh_keeps_pending_and_test_can_wake_backend(database_engine):
    refresh = AsyncMock()
    refresh.refresh.side_effect = [RuntimeError(), None]
    push = CalendarPush(
        async_sessionmaker(database_engine),
        refresh,
        SecretStr(secrets.token_hex()),
        SecretStr(secrets.token_hex()),
        "https://be.invalid",
        asyncio.Event(),
    )
    stamp = str(int(time.time()))
    signature = hmac.digest(
        push.signing_secret.get_secret_value().encode(), stamp.encode() + b".{}", "sha256"
    ).hex()
    assert await push.accept("test", "webhook.test", stamp, f"t={stamp},v1={signature}", b"{}")
    with pytest.raises(RuntimeError):
        await push.consume()
    assert not await push._pending(ready=True)
    assert await push.consume()
    assert len(await push._pending(ready=True)) == 1
    assert not await push._pending(ready=False)
