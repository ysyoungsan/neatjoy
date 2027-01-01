"""Conversation data safe to return after the database session closes."""

from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, PrivateAttr, field_validator

from .assessment import BookingAssessment
from .booking import BookingDraft, BookingPreferences
from .booking_draft import BookingDraftChange, BookingDraftUpdate, BookingProgress, BookingRevision
from .workflow import Contract

if TYPE_CHECKING:
    from backend_core.services.booking_draft_service import BookingContext


class ConversationSummary(Contract):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: Literal["open", "closed"]
    created_at: datetime


class PropertyOption(Contract):
    """Address shown to the customer, identified by their own property link."""

    model_config = ConfigDict(from_attributes=True)

    customer_property_id: UUID
    street_address: str
    suburb: str
    region: str
    postcode: str
    country_code: str


class PropertySelection(Contract):
    selected_customer_property_id: UUID | None
    booking_revision: BookingRevision


class PropertyRegistrationResult(PropertySelection):
    customer_property_id: UUID


class PropertyOptions(PropertySelection):
    properties: list[PropertyOption]


class BookingConfirmation(Contract):
    """The only values a customer sends back from a booking review."""

    booking_revision: BookingRevision
    review_key: str = Field(pattern=r"^[a-f0-9]{64}$")


class BookingReview(BookingConfirmation, BookingPreferences):
    property: PropertyOption
    service_name: str
    frequency_name: str
    bathroom_count: int
    assessment: BookingAssessment
    answer_labels: dict[str, str]
    owner_review_required: bool


class BookingReceipt(Contract):
    ticket_id: UUID


class MessageResult(Contract):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    sequence_no: int
    role: Literal["customer", "assistant"]
    content_json: dict[str, JsonValue] = Field(repr=False)
    client_message_key: str | None
    reply_to_message_id: UUID | None
    created_at: datetime

    @property
    def text(self) -> str:
        blocks = self.content_json.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("Message has no content blocks")
        parts = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
        if not parts:
            raise ValueError("Message has no readable text")
        return "\n".join(parts)


class ConversationHistory(Contract):
    conversation: ConversationSummary
    messages: list[MessageResult]


class JoyReply(Contract):
    """Joy may suggest one website action. Only the server supplies its revision."""

    model_config = ConfigDict(hide_input_in_errors=True, frozen=True)

    text: str = Field(repr=False)
    action: Literal["none", "request_sign_in", "select_property", "register_property", "review_booking"]

    @property
    def is_booking_action(self) -> bool:
        return self.action not in ("none", "request_sign_in")

    def validate_visitor(self, *, is_guest: bool) -> None:
        if is_guest and self.is_booking_action:
            raise ValueError("Booking actions require an authenticated customer")
        if not is_guest and self.action == "request_sign_in":
            raise ValueError("Joy cannot request sign-in from an authenticated customer")

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Expected non-blank text without null characters")
        return value


class PendingTurn(Contract):
    """Detached input for one run. Booking data stays outside the message history."""

    history: list[MessageResult] = Field(min_length=1)
    booking_draft: BookingDraft | None = Field(default=None, exclude=True, repr=False)
    booking_revision: BookingRevision = Field(default=0, exclude=True, frozen=True)
    selected_customer_property_id: UUID | None = Field(default=None, exclude=True, repr=False, frozen=True)
    _booking_update: BookingDraftUpdate | None = PrivateAttr(default=None)

    @property
    def customer_message(self) -> MessageResult:
        return self.history[-1]

    def stage_booking_changes(
        self, changes: list[BookingDraftChange], *, context: "BookingContext | None" = None,
    ) -> BookingProgress | None:
        """Preview the combined batch before replacing previously accepted edits."""
        if not changes:
            raise ValueError("A booking change is required")
        staged = self._booking_update.changes if self._booking_update else []
        update = BookingDraftUpdate(booking_revision=self.booking_revision, changes=staged + changes)
        progress = None
        if context is not None:
            progress = context.evaluate(self.booking_draft or BookingDraft(), self.booking_revision, update.changes)
        self._booking_update = update
        return progress

    @property
    def booking_update(self) -> BookingDraftUpdate | None:
        return self._booking_update


class ConversationTurn(Contract):
    customer_message: MessageResult
    assistant_message: MessageResult
