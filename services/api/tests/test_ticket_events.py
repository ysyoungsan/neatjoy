"""SSE frames and delivery to authenticated recipients in one Flask process."""

import json
from contextlib import ExitStack, closing
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.queue_message import ApprovalRequest, InputRequestMessage, TicketStatusChanged
from src.app import create_app
from src.config import TicketEventConfig
from src.schemas import SSE_EVENT
from src.services import ticket_event_service
from src.services.ticket_event_service import TicketEventService
from src.services.ticket_events import ticket_updated


CUSTOMER = TicketRecipient("customer", uuid4())
OWNER = TicketRecipient("owner", CUSTOMER.id)
TICKET = uuid4()
SYNC = 'event: sync\ndata: {"schema_version":1}\n\n'
STATUS = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=TICKET)
APPROVAL = ApprovalRequest(schema_version=1, message_type="approval_request", ticket_id=TICKET, approval_id=uuid4())
INPUT = InputRequestMessage(schema_version=1, message_type="input_request", ticket_id=TICKET, input_request_id=uuid4())


@pytest.fixture
def events():
    return TicketEventService(TicketEventConfig(SSE_QUEUE_SIZE=2, SSE_HEARTBEAT_SECONDS=1), MagicMock())


@pytest.mark.parametrize("message", [STATUS, APPROVAL, INPUT])
def test_worker_updates_only_send_the_event_name_version_and_relevant_ids(events, message):
    with closing(events.subscribe(CUSTOMER)) as stream:
        assert next(stream) == SYNC
        events.on_ticket_updated(None, message=message, recipient=CUSTOMER)
        name, data, blank, end = next(stream).split("\n")
        assert name == f"event: {message.message_type}"
        assert data.startswith("data: ") and blank == end == ""
        assert json.loads(data[6:]) == message.model_dump(mode="json", exclude={"message_type"})


@pytest.mark.parametrize("fields", [
    {"message_type": "sync", "ticket_id": str(TICKET)},
    {"message_type": "sync", "schema_version": True},
    {"message_type": "sync", "schema_version": 2},
    {"message_type": "sync", "schema_version": "1"},
    {"message_type": "approval_decided", "ticket_id": str(TICKET), "approval_id": str(uuid4())},
    {"message_type": "approval_request", "ticket_id": str(TICKET)},
    {"message_type": "input_request", "ticket_id": str(TICKET), "approval_id": str(uuid4())},
    {"message_type": "ticket_status_changed", "ticket_id": "invalid"},
    {"message_type": "ticket_status_changed", "ticket_id": str(TICKET), "status": "closed"},
])
def test_reject_invalid_event_data(fields):
    with pytest.raises(ValidationError):
        SSE_EVENT.validate_json(json.dumps({"schema_version": 1, **fields}))


def test_slow_tab_gets_a_refresh_and_other_tabs_keep_receiving_events(events):
    with closing(events.subscribe(CUSTOMER)) as slow, closing(events.subscribe(CUSTOMER)) as fast:
        assert next(slow) == next(fast) == SYNC
        for message in (STATUS, APPROVAL, INPUT):
            events.on_ticket_updated(None, message=message, recipient=CUSTOMER)
            assert next(fast).startswith(f"event: {message.message_type}\n")
        assert next(slow) == SYNC
        fast.close()
        events.on_ticket_updated(None, message=STATUS, recipient=CUSTOMER)
        assert next(slow).startswith("event: ticket_status_changed\n")
    assert not events._connections
    with closing(events.subscribe(CUSTOMER)) as reconnected:
        assert next(reconnected) == SYNC


def test_customer_sync_reaches_every_tab_only_for_that_customer(events):
    other = TicketRecipient("customer", uuid4())
    with ExitStack() as stack:
        tabs = [stack.enter_context(closing(events.subscribe(who))) for who in (CUSTOMER, CUSTOMER, OWNER, other)]
        for stream in tabs:
            assert next(stream) == SYNC
        events.sync_after_decision(CUSTOMER)
        for target in (OWNER, other):
            events.on_ticket_updated(None, recipient=target, message=APPROVAL)
        assert next(tabs[0]) == next(tabs[1]) == SYNC
        assert next(tabs[2]).startswith("event: approval_request\n")
        assert next(tabs[3]).startswith("event: approval_request\n")
    events._session_factory.assert_not_called()


def test_owner_sync_reaches_all_active_reviewers_only(events):
    colleague = TicketRecipient("owner", uuid4())
    inactive = TicketRecipient("owner", uuid4())
    events.sync_after_decision(OWNER)
    events._session_factory.assert_not_called()
    session = events._session_factory.return_value.__enter__.return_value
    session.scalars.return_value = [OWNER.id, colleague.id]
    with ExitStack() as stack:
        streams = {}
        for target in (OWNER, colleague, inactive, CUSTOMER):
            stream = stack.enter_context(closing(events.subscribe(target)))
            assert next(stream) == SYNC
            streams[target] = stream
        events.sync_after_decision(OWNER)
        assert next(streams[OWNER]) == next(streams[colleague]) == SYNC
        for target in (inactive, CUSTOMER):
            events.on_ticket_updated(None, recipient=target, message=APPROVAL)
            assert next(streams[target]).startswith("event: approval_request\n")
    session.scalars.assert_called_once()


def test_signal_is_scoped_to_its_flask_app(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    first, second = create_app(), create_app()
    with closing(second.extensions["ticket_event_service"].subscribe(CUSTOMER)) as stream:
        assert next(stream) == SYNC
        ticket_updated.send(first, recipient=CUSTOMER, message=INPUT)
        ticket_updated.send(second, recipient=CUSTOMER, message=STATUS)
        assert next(stream).startswith("event: ticket_status_changed\n")


def test_idle_heartbeat_and_connection_deadline(events, monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(ticket_event_service, "monotonic", clock)
    wait = Mock(return_value=False)
    monkeypatch.setattr(ticket_event_service.Condition, "wait_for", wait)
    with closing(events.subscribe(CUSTOMER)) as stream:
        assert next(stream) == SYNC
        assert next(stream) == ": heartbeat\n\n"
        assert wait.call_args.args[1] == 1
        clock.return_value = 300
        assert next(stream, None) is None
    assert not events._connections


def test_expiry_shortens_the_wait_and_drops_late_frames(events, monkeypatch):
    monkeypatch.setattr(ticket_event_service, "time", lambda: 100)
    assert list(events.subscribe(CUSTOMER, expires_at=100)) == []
    monkeypatch.setattr(ticket_event_service, "monotonic", Mock(side_effect=[0, 0, 0.5]))
    receive = Mock(return_value=SYNC)
    monkeypatch.setattr(ticket_event_service._Connection, "receive", receive)
    assert list(events.subscribe(CUSTOMER, expires_at=100.5)) == [SYNC]
    receive.assert_called_once_with(0.5)
    assert not events._connections


def test_guest_cannot_subscribe(events):
    with pytest.raises(ValueError, match="customer or owner"):
        next(events.subscribe(TicketRecipient("guest", uuid4())))
