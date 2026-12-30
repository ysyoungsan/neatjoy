from uuid import UUID

from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE
from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class ConversationQuery(PageQuery):
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


class HistoryQuery(PageQuery):
    after_sequence: int = Field(default=0, ge=0, le=2**31 - 1)
