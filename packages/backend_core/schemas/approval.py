"""Public details needed to decide a pending booking or an exact Quote revision."""

from datetime import datetime
from uuid import UUID

from pydantic import Field, JsonValue, SerializeAsAny, model_validator

from .assessment import BookingAssessment
from .booking import BookingPreferences
from .conversation import PropertyOption
from .rules import MAX_AMOUNT_MINOR, MISSING, PositiveCount
from .workflow import Contract, Key


class PendingApproval(Contract):
    ticket_id: UUID
    approval_id: UUID
    requested_at: datetime
    approval_expires_at: datetime | None
    property: PropertyOption


class PendingQuote(PendingApproval):
    quote_id: UUID
    revision: PositiveCount
    scope: dict[str, JsonValue]
    terms: dict[str, JsonValue]
    total_minor: int = Field(ge=0, le=MAX_AMOUNT_MINOR)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    expires_at: datetime | None


class PendingOwnerReview(PendingApproval, BookingPreferences):
    service: Key
    frequency: Key
    bathroom_count: PositiveCount
    assessment: SerializeAsAny[BookingAssessment | MISSING] = MISSING
    condition_flags: list[Key] | MISSING = MISSING

    @model_validator(mode="after")
    def validate_answers(self):
        if (self.assessment is MISSING) == (self.condition_flags is MISSING):
            raise ValueError("Expected either an assessment or legacy condition flags")
        if self.assessment is not MISSING and len(self.assessment.bathrooms) != self.bathroom_count:
            raise ValueError("Expected an assessment for each bathroom")
        return self


class PendingQuotes(Contract):
    quotes: list[PendingQuote]
    next_offset: int | None = Field(ge=0)


class PendingOwnerReviews(Contract):
    reviews: list[PendingOwnerReview]
    next_offset: int | None = Field(ge=0)
