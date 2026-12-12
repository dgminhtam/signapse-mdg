"""One scheduler per database. Persist before ACK and publish only committed data."""

import asyncio
import hashlib
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.observability import log_event
from app.db.models import CalendarDelivery as Delivery
from app.services.economic_calendar_refresh import EconomicCalendarRefreshService

logger = logging.getLogger(__name__)
KINDS = {
    "webhook.test",
    "result.published",
    "schedule.cancelled",
    "schedule.rescheduled",
    "consensus.updated",
    "event.added",
}


class CalendarPush:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        refresh: EconomicCalendarRefreshService,
        signing_secret: SecretStr,
        callback_secret: SecretStr,
        url: str,
        notifications: asyncio.Event,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.sessions = sessions
        self.refresh = refresh
        self.signing_secret = signing_secret
        self.callback_secret = callback_secret
        self.url = url
        self.transport = transport
        self.incoming = asyncio.Event()
        self.notifications = notifications
        self.tasks: list[asyncio.Task[None]] = []

    async def accept(
        self, identifier: str, kind: str, stamp: str, signature: str, body: bytes
    ) -> bool:
        if (
            not identifier
            or len(identifier) > 256
            or kind not in KINDS
            or len(stamp) != 10
            or not stamp.isascii()
            or not stamp.isdecimal()
            or abs(time.time() - int(stamp)) > 300
        ):
            return False
        digest = hmac.digest(
            self.signing_secret.get_secret_value().encode(), stamp.encode() + b"." + body, "sha256"
        ).hex()
        if not hmac.compare_digest(signature.encode(), f"t={stamp},v1={digest}".encode()):
            return False
        # The delivery header is not covered by the signature. Also deduplicate signed bytes.
        key = hashlib.sha256(identifier.encode()).hexdigest()[:32]
        async with self.sessions.begin() as session:
            accepted = await session.scalar(
                insert(Delivery)
                .values(id=key, kind=kind, fingerprint=hashlib.sha256(digest.encode()).hexdigest())
                .on_conflict_do_nothing()
                .returning(Delivery.id)
            )
        if accepted:
            self.incoming.set()
        log_event(
            logger,
            logging.INFO,
            "calendar_webhook_received",
            delivery_id=key,
            delivery_type=kind,
            skipped_count=int(not accepted),
        )
        return True

    def start(self) -> None:
        for wake, process in [(self.incoming, self.consume), (self.notifications, self.notify)]:
            wake.set()
            self.tasks.append(asyncio.create_task(self._run(wake, process)))

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _run(self, wake: asyncio.Event, process: Callable[[], Awaitable[bool]]) -> None:
        delay = 1
        while True:
            try:
                await asyncio.wait_for(wake.wait(), timeout=60)
            except TimeoutError:
                pass
            wake.clear()
            try:
                while await process():
                    delay = 1
            except Exception as exc:
                log_event(
                    logger,
                    logging.ERROR,
                    "calendar_push_retry",
                    operation=process.__name__,
                    exception_type=type(exc).__name__,
                    retry_in_ms=delay * 1000,
                )
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)
                wake.set()

    async def _pending(self, *, ready: bool) -> list[str]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(Delivery.id)
                    .where(
                        Delivery.delivered_at.is_(None),
                        Delivery.refreshed_at.is_not(None)
                        if ready
                        else Delivery.refreshed_at.is_(None),
                    )
                    .order_by(Delivery.received_at, Delivery.id)
                    .limit(1000)
                )
            )

    async def consume(self) -> bool:
        # Coalesce deliveries from a single provider publication.
        await asyncio.sleep(0.1)
        ids = await self._pending(ready=False)
        if not ids:
            return False
        # Re-read authoritative data. Never apply an out-of-order webhook body as an event.
        await self.refresh.refresh(wait=True)
        async with self.sessions.begin() as session:
            await session.execute(
                update(Delivery)
                .where(Delivery.id.in_(ids))
                .values(refreshed_at=func.now(), delivered_at=func.now())
            )
            # Also exercise the return path on a provider test with an unchanged snapshot.
            tests = await session.scalar(
                select(func.count())
                .select_from(Delivery)
                .where(Delivery.id.in_(ids), Delivery.kind == "webhook.test")
            )
            if tests:
                session.add(Delivery(id=uuid4().hex, kind="calendar.test", refreshed_at=func.now()))
        if tests:
            self.notifications.set()
        log_event(
            logger, logging.INFO, "calendar_webhook_processed", delivery_id=ids[0], count=len(ids)
        )
        return True

    async def notify(self) -> bool:
        ids = await self._pending(ready=True)
        if not ids:
            return False
        # A retry must not acknowledge changes committed after the previous attempt.
        # Bind the callback ID to the exact batch, including its final member.
        batch = hashlib.sha256("".join(ids).encode()).hexdigest()[:32]
        stamp = str(int(time.time()))
        signature = hmac.digest(
            self.callback_secret.get_secret_value().encode(), f"{stamp}.{batch}".encode(), "sha256"
        ).hex()
        started = time.monotonic()
        async with httpx.AsyncClient(
            timeout=20, transport=self.transport, trust_env=False
        ) as client:
            response = await client.post(
                self.url,
                headers={"X-MDG-Id": batch, "X-MDG-Timestamp": stamp, "X-MDG-Signature": signature},
            )
        log_event(
            logger,
            logging.INFO,
            "calendar_backend_notification",
            delivery_id=batch,
            count=len(ids),
            upstream_status=response.status_code,
            latency_ms=round((time.monotonic() - started) * 1000, 3),
        )
        if response.status_code != 204:
            raise RuntimeError("Backend declined calendar notification")
        async with self.sessions.begin() as session:
            await session.execute(
                update(Delivery).where(Delivery.id.in_(ids)).values(delivered_at=func.now())
            )
        return True
