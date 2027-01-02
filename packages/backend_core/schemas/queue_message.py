"""Shared PGMQ message bodies for Flask and the Worker."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field, TypeAdapter

from .state import RecordId
from .workflow import Contract


MESSAGE_SCHEMA_VERSION = 1


class QueueMessage(Contract):
    """Common fields. Validate incoming messages with the destination queue's adapter."""

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    schema_version: int = Field(ge=MESSAGE_SCHEMA_VERSION, le=MESSAGE_SCHEMA_VERSION)
    message_type: str
    ticket_id: RecordId


class TicketCreated(QueueMessage):
    message_type: Literal["ticket_created"]


class ApprovalDecided(QueueMessage):
    message_type: Literal["approval_decided"]
    approval_id: RecordId


class InputResponded(QueueMessage):
    message_type: Literal["input_responded"]
    input_request_id: RecordId


class ApprovalRequest(QueueMessage):
    message_type: Literal["approval_request"]
    approval_id: RecordId


class InputRequestMessage(QueueMessage):
    message_type: Literal["input_request"]
    input_request_id: RecordId


class TicketStatusChanged(QueueMessage):
    message_type: Literal["ticket_status_changed"]


TicketExecutionMessage = Annotated[
    TicketCreated | ApprovalDecided | InputResponded, Field(discriminator="message_type")
]
TicketEventMessage = Annotated[
    ApprovalRequest | InputRequestMessage | TicketStatusChanged, Field(discriminator="message_type")
]

TICKET_EXECUTION_MESSAGE = TypeAdapter(TicketExecutionMessage)
TICKET_EVENT_MESSAGE = TypeAdapter(TicketEventMessage)
