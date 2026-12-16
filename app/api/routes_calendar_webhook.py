import asyncio

from fastapi import APIRouter, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.services.calendar_push import CalendarPush

router = APIRouter(tags=["economic-calendar"])
MAX_BYTES = 1024 * 1024


@router.post(
    "/v1/webhooks/finance-calendar",
    status_code=204,
    response_class=Response,
    summary="Receive a signed Finance Calendar delivery",
    description="Internal relay. HMAC-SHA256 over timestamp, a dot and the exact body bytes. "
    "Accepts a five-minute timestamp skew and at most 1 MiB. Duplicate deliveries return 204.",
    responses={
        204: {"description": "Durably accepted or duplicate"},
        401: {"description": "Invalid delivery headers, timestamp or signature"},
        413: {"description": "Body too large"},
        503: {"description": "Disabled or temporarily unavailable"},
    },
    openapi_extra={
        "security": [{"FinanceCalendarSignature": []}],
        "parameters": [
            {
                "name": "X-FC-Webhook-" + name,
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
                "description": description,
            }
            for name, description in [
                ("Id", "Provider delivery ID"),
                ("Type", "Subscribed event type or webhook.test"),
                ("Timestamp", "Unix seconds"),
                ("Signature", "t=<timestamp>,v1=<hex HMAC>"),
            ]
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "object"}}},
        },
    },
)
async def finance_calendar_webhook(request: Request) -> Response:
    push: CalendarPush | None = getattr(request.app.state, "calendar_push", None)
    if push is None:
        return Response(status_code=503)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BYTES:
            return Response(status_code=413)
        body.extend(chunk)
    headers = request.headers
    try:
        async with asyncio.timeout(4):
            accepted = await push.accept(
                headers.get("X-FC-Webhook-Id", ""),
                headers.get("X-FC-Webhook-Type", ""),
                headers.get("X-FC-Webhook-Timestamp", ""),
                headers.get("X-FC-Webhook-Signature", ""),
                bytes(body),
            )
    except TimeoutError, SQLAlchemyError:
        return Response(status_code=503)
    return Response(status_code=204 if accepted else 401)
