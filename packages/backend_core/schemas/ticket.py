"""Ticket requests, customer-facing status and versioned Job plans."""

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from .conversation import PropertyOption
from .state import RecordId
from .statuses import TicketClosureReason, TicketStatus
from .workflow import Contract, Key


class CustomerTicketStatus(Contract):
    """Submitted is a receipt awaiting the Worker's first State."""

    ticket_id: UUID
    property: PropertyOption
    submitted_at: datetime
    updated_at: datetime
    status: TicketStatus | Literal["submitted"]
    closure_reason: TicketClosureReason | None

    @model_validator(mode="after")
    def validate_closure(self):
        if (self.status == "closed") != (self.closure_reason is not None):
            raise ValueError("Only a closed Ticket has a closure reason")
        return self


class TicketRequest(Contract):
    ticket_type_key: Key = Field(max_length=100)
    request_key: str = Field(min_length=1, max_length=150)
    request_json: dict[str, JsonValue]
    customer_property_id: UUID | None = None
    complaint_id: UUID | None = None
    feedback_id: UUID | None = None
    target_appointment_id: UUID | None = None
    target_recurring_service_id: UUID | None = None
    origin_conversation_id: UUID | None = None

    @model_validator(mode="after")
    def validate_request(self):
        if self.request_key != self.request_key.strip():
            raise ValueError("request_key must not contain surrounding whitespace")
        if (self.complaint_id or self.feedback_id) and not self.customer_property_id:
            raise ValueError("Complaint and feedback require a customer property")
        json.dumps(self.request_json, allow_nan=False)
        return self


class PlannedJob(Contract):
    name: str = Field(min_length=1, max_length=150)
    workflow_id: RecordId

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Job name cannot be blank")
        return value


class JobPlan(Contract):
    jobs: list[PlannedJob] = Field(min_length=1)
