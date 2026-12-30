"""Shared contracts for the one-off booking Workflow."""

from datetime import date
from typing import Annotated, Literal

from pydantic import Field, field_validator

try:
    from pydantic import MISSING
except ImportError:  # The Worker still uses Pydantic 2.12.
    from pydantic.experimental.missing_sentinel import MISSING

from .workflow import Contract


QUOTE_APPROVAL_HANDLER = "request_quote_approval"
OWNER_APPROVAL_HANDLER = "request_owner_approval"
OWNER_APPROVAL_OUTPUT = "owner_approval"
BookingFrequency = Literal["one_off"]
ConditionFlag = Literal[
    "heavy_buildup", "oversized_bathroom", "fragile_surfaces",
    "hazardous_conditions", "other", "unsure",
]


class BookingRequest(Contract):
    schema_version: int = Field(ge=1, le=1)
    frequency: BookingFrequency
    service: Literal["regular_bathroom_cleaning", "deep_bathroom_cleaning", "shower_only"]
    bathroom_count: int = Field(ge=1)
    condition_flags: list[ConditionFlag] = Field(json_schema_extra={"uniqueItems": True})

    # Omitted preferences stay absent from JSON. Explicit null is invalid.
    preferred_date: date | MISSING = MISSING
    preferred_time: Literal["morning", "afternoon"] | MISSING = MISSING
    access_notes: Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")] | MISSING = MISSING

    @field_validator("condition_flags")
    @classmethod
    def unique_flags(cls, flags: list[ConditionFlag]) -> list[ConditionFlag]:
        if len(set(flags)) != len(flags):
            raise ValueError("Duplicate condition flag")
        return flags

    @field_validator("preferred_date", mode="before")
    @classmethod
    def parse_date(cls, value: object) -> date:
        if not isinstance(value, str):
            raise ValueError("Expected a YYYY-MM-DD date")
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError("Expected a YYYY-MM-DD date")
        return day
