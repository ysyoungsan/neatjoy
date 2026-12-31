"""Public details of pending approvals and issued Quote revisions."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, SerializeAsAny, model_validator

from .assessment import BookingAssessment
from .booking import BookingPreferences
from .conversation import PropertyOption
from .rules import MAX_AMOUNT_MINOR, MISSING, PositiveCount
from .statuses import ApprovalDecision
from .workflow import Contract, Key


class PendingApproval(Contract):
    ticket_id: UUID
    approval_id: UUID
    requested_at: datetime
    approval_expires_at: datetime | None
    property: PropertyOption


class QuoteDetails(Contract):
    quote_id: UUID
    revision: PositiveCount
    scope: dict[str, JsonValue]
    terms: dict[str, JsonValue]
    total_minor: int = Field(ge=0, le=MAX_AMOUNT_MINOR)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    expires_at: datetime | None

    @classmethod
    def from_quote(cls, quote, **details) -> Self:
        return cls(
            quote_id=quote.id, revision=quote.revision, scope=quote.scope_json, terms=quote.terms_json,
            total_minor=quote.total_minor, currency=quote.currency, expires_at=quote.expires_at, **details,
        )


class PendingQuote(PendingApproval, QuoteDetails):
    """An actionable offer and its approval request."""


IssuedQuoteStatus = Literal["offered", "accepted", "declined", "expired", "superseded"]


class QuoteHistoryItem(QuoteDetails):
    ticket_id: UUID
    property: PropertyOption
    created_at: datetime
    status: IssuedQuoteStatus
    decision: ApprovalDecision | None
    decided_at: datetime | None

    @model_validator(mode="after")
    def validate_decision(self):
        if (self.decision is None) != (self.decided_at is None):
            raise ValueError("A decision requires its recorded time")
        return self


class QuoteHistory(Contract):
    quotes: list[QuoteHistoryItem]
    next_offset: int | None = Field(ge=0)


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
