"""Conversation data safe to return after the database session closes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, field_validator

from .workflow import Contract


class ConversationSummary(Contract):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: Literal["open", "closed"]
    created_at: datetime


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
    """Recent visible messages in order, including the unanswered message once."""

    history: list[MessageResult] = Field(min_length=1)

    @property
    def customer_message(self) -> MessageResult:
        return self.history[-1]


class ConversationTurn(Contract):
    customer_message: MessageResult
    assistant_message: MessageResult
