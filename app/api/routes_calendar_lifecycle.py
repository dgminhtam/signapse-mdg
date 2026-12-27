from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.openapi import DATABASE_UNAVAILABLE_RESPONSE, RAW_QUERY_DESCRIPTION, error_response
from app.api.routes_economic_calendar import (
    CALENDAR_PAGE_PARAMETERS,
    EconomicCalendarEventResponse,
    _event_response,
    get_economic_calendar_repository,
    parse_calendar_page,
)
from app.domain.economic_calendar import EconomicCalendarRepository

router = APIRouter(prefix="/v1", tags=["economic-calendar"])


class CalendarChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changeId: int = Field(gt=0, description="Committed version. Gaps are valid.")
    key: str = Field(description="Stable occurrence key across reschedules and cancellation.")


class CalendarUpsert(CalendarChange):
    operation: Literal["UPSERT"]
    event: EconomicCalendarEventResponse


class CalendarCancellation(CalendarChange):
    operation: Literal["CANCELLED"]
    event: None = Field(description="Always null. Remove pending schedules for this key.")


class CalendarLifecyclePage(BaseModel):
    changes: list[
        Annotated[CalendarUpsert | CalendarCancellation, Field(discriminator="operation")]
    ]
    cursor: int = Field(ge=0, description="Final changeId or input after for an empty page.")
    hasMore: bool = Field(description="Read again with after=cursor while true.")


@router.get(
    "/economic-calendar/lifecycle/changes",
    summary="Replay current calendar occurrences and confirmed cancellations",
    description="Start at zero with a dedicated checkpoint for the configured source. "
    "Finance Calendar includes macro and supported crypto occurrences, excluding legacy MT5. "
    "Rows are the latest committed state per key in ascending changeId order, not full history. "
    "A key can repeat across pages. Apply only newer versions, replace scheduledAt on UPSERT, "
    "and retain the CANCELLED version even after removing a pending occurrence. Recheck the "
    "version at execution. Persist cursor only after applying the full page successfully. "
    "Missing rows do not imply cancellation. Check coverage and catch up through asOfCursor "
    "before trusting an empty range. " + RAW_QUERY_DESCRIPTION,
    openapi_extra=CALENDAR_PAGE_PARAMETERS,
    responses={
        200: {
            "description": "Committed changes, possibly empty.",
            "content": {
                "application/json": {"example": {"changes": [], "cursor": 0, "hasMore": False}}
            },
        },
        400: error_response(
            "INVALID_CURSOR or INVALID_LIMIT.", "INVALID_CURSOR", "Invalid calendar cursor."
        ),
        503: DATABASE_UNAVAILABLE_RESPONSE,
    },
)
async def get_calendar_lifecycle(
    request: Request,
    repository: Annotated[EconomicCalendarRepository, Depends(get_economic_calendar_repository)],
) -> CalendarLifecyclePage:
    page, cursor, more = await repository.lifecycle_changes(*parse_calendar_page(request))
    return CalendarLifecyclePage(
        changes=[
            CalendarCancellation(
                changeId=row.change_id, operation="CANCELLED", key=row.key, event=None
            )
            if row.event is None
            else CalendarUpsert(
                changeId=row.change_id,
                operation="UPSERT",
                key=row.key,
                event=_event_response(row.event),
            )
            for row in page
        ],
        cursor=cursor,
        hasMore=more,
    )
