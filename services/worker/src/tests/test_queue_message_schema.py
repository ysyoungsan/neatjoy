"""The same message contracts apply to Python producers and decoded PGMQ JSON."""

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.queue_message import (
    TICKET_EVENT_MESSAGE,
    TICKET_EXECUTION_MESSAGE,
    ApprovalDecided,
    ApprovalRequest,
    InputRequestMessage,
    InputResponded,
    TicketCreated,
    TicketStatusChanged,
)


@pytest.mark.parametrize("adapter, tag, model, reference", [
    (TICKET_EXECUTION_MESSAGE, "ticket_created", TicketCreated, None),
    (TICKET_EXECUTION_MESSAGE, "approval_decided", ApprovalDecided, "approval_id"),
    (TICKET_EXECUTION_MESSAGE, "input_responded", InputResponded, "input_request_id"),
    (TICKET_EVENT_MESSAGE, "approval_request", ApprovalRequest, "approval_id"),
    (TICKET_EVENT_MESSAGE, "input_request", InputRequestMessage, "input_request_id"),
    (TICKET_EVENT_MESSAGE, "ticket_status_changed", TicketStatusChanged, None),
])
def test_message_round_trip_and_queue_direction(adapter, tag, model, reference):
    ticket_id = uuid4()
    body = {"schema_version": 1, "message_type": tag, "ticket_id": str(ticket_id)}
    if reference:
        body[reference] = str(uuid4())

    message = adapter.validate_python(body)
    assert type(message) is model
    assert message.ticket_id == ticket_id
    if reference:
        assert getattr(message, reference) == UUID(body[reference])
        with pytest.raises(ValidationError):
            adapter.validate_python(body | {reference: "invalid"})
    assert message.model_dump(mode="json") == body
    assert adapter.validate_json(adapter.dump_json(message)) == message

    other = TICKET_EVENT_MESSAGE if adapter is TICKET_EXECUTION_MESSAGE else TICKET_EXECUTION_MESSAGE
    with pytest.raises(ValidationError):
        other.validate_python(body)

    for field in body:
        incomplete = body.copy()
        del incomplete[field]
        with pytest.raises(ValidationError):
            adapter.validate_python(incomplete)


@pytest.mark.parametrize("field, value", [
    ("schema_version", 0),
    ("schema_version", 2),
    ("schema_version", True),
    ("schema_version", 1.0),
    ("schema_version", "1"),
    ("message_type", "unknown"),
    ("ticket_id", "invalid"),
    ("approval_id", None),
    ("input_request_id", "00000000-0000-0000-0000-000000000001"),
    ("decision", "approved"),
    ("state_version", 4),
    ("msg_id", 7),
])
def test_invalid_or_unexpected_fields(field, value):
    body = {
        "schema_version": 1,
        "message_type": "approval_decided",
        "ticket_id": str(uuid4()),
        "approval_id": str(uuid4()),
    }
    body[field] = value
    with pytest.raises(ValidationError):
        TICKET_EXECUTION_MESSAGE.validate_python(body)
