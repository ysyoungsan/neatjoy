"""Shared application settings for Flask, the Worker and configuration publication."""

import os
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, field_validator, model_validator
from sqlalchemy.exc import ArgumentError

from backend_core.database import Database
from backend_core.schemas.reconciliation import RECONCILIATION_TYPE
from backend_core.schemas.workflow import Key


_IDENTIFIER = r"^[a-z_][a-z0-9_]*$"
# PGMQ 1.5.1 rejects names of 48 characters or more.
QueueName = Annotated[str, Field(pattern=_IDENTIFIER, max_length=47)]
ChannelName = Annotated[str, Field(pattern=_IDENTIFIER, max_length=63)]
PositiveInteger = Annotated[int, Field(gt=0, le=2_147_483_647)]


class MessagingConfig(BaseModel):
    """Settings shared by the producers and consumers of both Ticket queues."""

    model_config = ConfigDict(
        frozen=True, strict=True, extra="forbid", validate_by_name=True, hide_input_in_errors=True,
    )

    execution_queue: QueueName = Field("ticket_execution", alias="PGMQ_EXECUTION_QUEUE")
    events_queue: QueueName = Field("ticket_events", alias="PGMQ_EVENTS_QUEUE")
    ready_channel: ChannelName = Field("ticket_ready", alias="TICKET_READY_CHANNEL")
    updated_channel: ChannelName = Field("ticket_updated", alias="TICKET_UPDATED_CHANNEL")
    batch_size: PositiveInteger = Field(1, alias="PGMQ_BATCH_SIZE")
    visibility_timeout_seconds: PositiveInteger = Field(60, alias="PGMQ_VISIBILITY_TIMEOUT_SECONDS")
    reconnect_delay_seconds: PositiveInteger = Field(5, alias="LISTEN_RECONNECT_DELAY_SECONDS")
    listen_database_url: SecretStr | None = Field(None, alias="LISTEN_DATABASE_URL", repr=False)

    @classmethod
    def from_env(cls) -> Self:
        settings = {}
        for field in cls.model_fields.values():
            if field.alias and field.alias in os.environ:
                settings[field.alias] = os.environ[field.alias]
        return cls.model_validate(settings)

    @field_validator("batch_size", "visibility_timeout_seconds", "reconnect_delay_seconds", mode="before")
    @classmethod
    def parse_integer(cls, value):
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return value

    @field_validator("listen_database_url")
    @classmethod
    def validate_listener_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            try:
                Database.parse_url(value.get_secret_value())
            except ArgumentError as error:
                raise ValueError(str(error)) from None
        return value

    @model_validator(mode="after")
    def validate_directions(self) -> Self:
        if self.execution_queue == self.events_queue:
            raise ValueError("PGMQ_EXECUTION_QUEUE and PGMQ_EVENTS_QUEUE must differ")
        if self.ready_channel == self.updated_channel:
            raise ValueError("TICKET_READY_CHANNEL and TICKET_UPDATED_CHANNEL must differ")
        return self


# Immutable defaults for direct service use. Flask and the Worker pass their startup settings.
DEFAULT_MESSAGING = MessagingConfig()


class BookingConfig:
    @staticmethod
    def validate_key(value: str) -> str:
        key = TypeAdapter(Key).validate_python(value)
        if len(key) > 100 or key == RECONCILIATION_TYPE:
            raise ValueError("Invalid booking configuration key")
        return key

    @classmethod
    def ticket_type_key(cls) -> str:
        return cls.validate_key(os.getenv("BOOKING_TICKET_TYPE_KEY", "booking"))
