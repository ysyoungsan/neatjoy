"""Conversation data safe to return after the database session closes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, PrivateAttr, field_validator

from .booking import BookingDraft
from .booking_draft import BookingDraftChange, BookingDraftUpdate, BookingRevision
from .workflow import Contract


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


class ConversationHistory(Contract):
    conversation: ConversationSummary
    messages: list[MessageResult]


class JoyReply(Contract):
    """The only fields Joy can supply for a reply."""

    model_config = ConfigDict(hide_input_in_errors=True, frozen=True)

    text: str = Field(repr=False)
    action: Literal["none", "request_sign_in"]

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

    def stage_booking_changes(self, changes: list[BookingDraftChange]) -> None:
        """Collect trusted tool edits against the revision read when this run started."""
        staged = self._booking_update.changes if self._booking_update else []
        self._booking_update = BookingDraftUpdate(booking_revision=self.booking_revision, changes=staged + changes)

    @property
    def booking_update(self) -> BookingDraftUpdate | None:
        return self._booking_update


class ConversationTurn(Contract):
    customer_message: MessageResult
    assistant_message: MessageResult
