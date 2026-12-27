from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.openapi import DATABASE_UNAVAILABLE_RESPONSE, UtcTimestamp
from app.api.serialization import format_datetime
from app.core.config import Settings, get_settings
from app.db.models import CalendarCoverageModel
from app.db.session import get_session_factory
from app.domain.errors import DatabaseUnavailableError

router = APIRouter(prefix="/v1", tags=["economic-calendar"])


class CalendarCoverage(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    from_: UtcTimestamp | None = Field(alias="from", description="Inclusive UTC window start.")
    to: UtcTimestamp | None = Field(description="Exclusive UTC window end.")
    last_successful_sync_at: UtcTimestamp | None = Field(
        description="UTC completion of the last fully reconciled refresh, null until success."
    )
    last_attempt_at: UtcTimestamp | None = Field(description="Latest full refresh start in UTC.")
    last_attempt_status: Literal["UNKNOWN", "IN_PROGRESS", "FAILED", "INCOMPLETE", "SUCCESS"]
    stale_after_seconds: int = Field(ge=1, le=86400 * 365)
    fresh_until: UtcTimestamp | None = Field(description="Exclusive UTC freshness deadline.")
    complete: bool = Field(description="The latest attempt reconciled the full window.")
    fresh: bool = Field(description="Complete and within the configured freshness interval.")
    as_of_cursor: int = Field(ge=0, description="Lifecycle cursor required before evaluation.")


def coverage_response(
    state: CalendarCoverageModel | None, stale_after: int, now: datetime
) -> CalendarCoverage:
    def stamp(value: datetime | None) -> str | None:
        return format_datetime(value.astimezone(UTC)) if value else None

    last = state.last_successful_sync_at if state else None
    deadline = last + timedelta(seconds=stale_after) if last else None
    complete = bool(
        state
        and state.last_attempt_status == "SUCCESS"
        and last
        and state.window_start
        and state.window_end
        and state.window_start < state.window_end
    )
    return CalendarCoverage.model_validate(
        {
            "from": stamp(state.window_start) if state else None,
            "to": stamp(state.window_end) if state else None,
            "lastSuccessfulSyncAt": stamp(last),
            "lastAttemptAt": stamp(state.last_attempt_at) if state else None,
            "lastAttemptStatus": state.last_attempt_status if state else "UNKNOWN",
            "staleAfterSeconds": stale_after,
            "freshUntil": stamp(deadline),
            "complete": complete,
            "fresh": bool(complete and last and deadline and last <= now < deadline),
            "asOfCursor": state.as_of_cursor if state else 0,
        }
    )


@router.get(
    "/economic-calendar/coverage",
    summary="Read calendar lifecycle synchronization coverage",
    description="Only the active Finance Calendar lifecycle feed (FOREX and supported CRYPTO) "
    "can attest coverage. Other sources and uninitialized state return UNKNOWN. "
    "A negative conclusion requires complete and fresh, a requested interval inside [from,to), "
    "and successful application of lifecycle changes through asOfCursor. Recheck after paging. "
    "At freshUntil the data is stale. Failed or incomplete attempts retain the previous good "
    "bounds and deadline for diagnostics only. Callback receipts and probes do not renew them.",
    responses={
        200: {
            "description": "Current evidence for calendar evaluation, including unknown state.",
            "content": {
                "application/json": {
                    "example": {
                        "from": "2026-12-25T00:00:00Z",
                        "to": "2027-01-26T00:00:00Z",
                        "lastSuccessfulSyncAt": "2026-12-27T10:00:00Z",
                        "lastAttemptAt": "2026-12-27T09:59:57Z",
                        "lastAttemptStatus": "SUCCESS",
                        "staleAfterSeconds": 1807,
                        "freshUntil": "2026-12-27T10:30:07Z",
                        "complete": True,
                        "fresh": True,
                        "asOfCursor": 333798,
                    }
                }
            },
        },
        503: DATABASE_UNAVAILABLE_RESPONSE,
    },
)
async def get_calendar_coverage(
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CalendarCoverage:
    try:
        async with sessions() as session:
            state = await session.get(CalendarCoverageModel, settings.economic_calendar_provider)
    except SQLAlchemyError as exc:
        raise DatabaseUnavailableError(operation="economic_calendar.coverage") from exc
    return coverage_response(
        state, settings.economic_calendar_stale_after_seconds, datetime.now(UTC)
    )
