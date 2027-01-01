from http import HTTPStatus
from typing import Self
from uuid import UUID

from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE
from backend_core.schemas.booking_draft import BookingRevision
from backend_core.schemas.conversation import ConversationSummary
from backend_core.schemas.property import PropertyRegistration
from backend_core.schemas.statuses import ApprovalDecision
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ErrorResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    code: str
    error: str

    @classmethod
    def for_status(cls, status: HTTPStatus) -> Self:
        # The standard library renamed HTTP 413 across Python versions.
        if status == 413:
            return cls(code="payload_too_large", error="Payload Too Large")
        return cls(code=status.name.lower(), error=status.phrase)


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    decision: ApprovalDecision


class ApprovalDecisionResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    approval_id: UUID
    decision: ApprovalDecision


class ConversationList(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    conversations: list[ConversationSummary]


class HealthSchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: str
    service: str


class CustomerSignInRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)

    name: str | None = Field(default=None, min_length=1, pattern=r"^[^\x00]+$")


class CustomerSignInResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    customer_id: UUID


class PropertyRegistrationRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    booking_revision: BookingRevision
    property: PropertyRegistration


class PropertySelectionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    customer_property_id: UUID
    booking_revision: BookingRevision


class MessageSubmission(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    text: str
    client_message_key: str = Field(max_length=150)
    reply_to_message_id: UUID | None = None

    @field_validator("text", "client_message_key")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Expected non-blank text without null characters")
        return value


class PageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=100)


class OffsetQuery(PageQuery):
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


class TicketFilterQuery(OffsetQuery):
    ticket_id: UUID | None = None


class HistoryQuery(PageQuery):
    after_sequence: int = Field(default=0, ge=0, le=2**31 - 1)
