"""Monitoring v1. Broker milliseconds are native wall time, never UTC sequence."""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Price = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,18}(\.[0-9]{1,16})?$")]


class Gap(ValueError):
    pass


class Tick(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    ms: int = Field(gt=0, lt=253402300800000)
    ordinal: int = Field(ge=0)
    bid: Price
    ask: Price
    flags: int = Field(ge=0, le=4294967295)

    @field_validator("bid", "ask")
    @classmethod
    def positive(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("non-positive price")
        return value


def reconcile(
    anchor: list[Tick], page: list[Tick], generation: int, incoming: int, complete: bool
) -> list[Tick]:
    if generation != incoming:
        raise Gap("GENERATION")
    if not complete:
        raise Gap("PARTIAL")
    if not page:
        raise Gap("ANCHOR")
    previous = 0
    ordinal = 0
    for tick in page:
        if tick.ms < previous:
            raise Gap("ORDER")
        if tick.ms != previous:
            ordinal = 0
        if tick.ordinal != ordinal:
            raise Gap("ORDER")
        previous = tick.ms
        ordinal += 1
    if not anchor:
        return page
    boundary = anchor[0].ms
    group = [t for t in page if t.ms == boundary]
    if len(group) < len(anchor):
        raise Gap("ANCHOR")
    if group[: len(anchor)] != anchor:
        raise Gap("CONFLICT")
    return [t for t in page if t.ms > boundary or (t.ms == boundary and t.ordinal >= len(anchor))]
