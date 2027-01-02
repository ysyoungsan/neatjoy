"""Run Flask against the temporary PostgreSQL cluster created by test_booking_lifecycle."""

import json
import os
import sys
from contextlib import closing
from queue import Queue
from threading import Event
from unittest.mock import patch
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.pgmq import PgmqRepository
from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.queue_message import ApprovalRequest, TicketStatusChanged
from src.app import app, create_app
from src.schemas import SSE_EVENT, SyncEvent
from src.services.ticket_events import ticket_updated


def verify(scenario):
    engine = app.extensions["database_engine"]
    config = app.config["MESSAGING"]
    customer = TicketRecipient("customer", UUID(scenario["customer_id"]))
    common = dict(schema_version=1, ticket_id=UUID(scenario["ticket_id"]))
    status = TicketStatusChanged(**common, message_type="ticket_status_changed")
    approval = ApprovalRequest(**common, message_type="approval_request", approval_id=UUID(scenario["approval_id"]))
    received = Queue()
    idle = Event()
    read = PgmqRepository.read

    def observe_read(repository, queue):
        batch = read(repository, queue)
        if not batch:
            idle.set()
        return batch

    def record(sender, *, recipient, message):
        received.put((recipient, message))

    with (
        patch.object(PgmqRepository, "read", observe_read),
        ticket_updated.connected_to(record, app),
        closing(app.extensions["ticket_event_service"].subscribe(customer)) as stream,
        app.extensions["ticket_events"].running(),
    ):
        assert idle.wait(5), "Startup must drain every batch"
        assert [received.get(timeout=1) for _ in range(3)] == [
            (customer, status), (customer, status), (customer, approval),
        ]
        assert received.empty()
        idle.clear()
        assert next(stream) == SyncEvent(schema_version=1).encode()
        with Session(engine) as session, session.begin():
            repo = PgmqRepository(session, config)
            repo.send(config.events_queue, status)
            repo.send(config.events_queue, approval)
        assert idle.wait(5), "A committed notification must wake Flask before its 60-second poll"
        assert received.get(timeout=1) == (customer, status)
        assert received.get(timeout=1) == (customer, approval)
        assert received.empty()
        assert next(stream) == SSE_EVENT.validate_python(status.model_dump()).encode()
        assert next(stream) == SSE_EVENT.validate_python(approval.model_dump()).encode()

    # A failed subscriber leaves the delivery hidden until the visibility timeout.
    os.environ.update(API_EVENT_POLL_INTERVAL_SECONDS="1", PGMQ_VISIBILITY_TIMEOUT_SECONDS="1")
    retry_app = create_app()
    attempts = []

    def fail_once(sender, *, recipient, message):
        attempts.append((recipient, message))
        if len(attempts) == 1:
            raise RuntimeError("Temporary subscriber failure")
        record(sender, recipient=recipient, message=message)

    with Session(engine) as session, session.begin():
        PgmqRepository(session, config).send(config.events_queue, approval)
    with ticket_updated.connected_to(fail_once, retry_app), retry_app.extensions["ticket_events"].running():
        assert received.get(timeout=6) == (customer, approval)
    assert attempts == [(customer, approval)] * 2


if __name__ == "__main__":
    verify(json.load(sys.stdin))
    print(json.dumps("ok"))
