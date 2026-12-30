"""Conversation data safe to return after the database session closes."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue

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
