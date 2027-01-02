"""Worker consumption with committed messages on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from queue import Queue
from threading import Event
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models import InputRequest, Ticket
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.repositories.step_run import StepRunRepository
from backend_core.repositories.ticket_event import TicketEventRepository, TicketRecipient
from backend_core.schemas.queue_message import (
    ApprovalDecided, InputRequestMessage, InputResponded, TicketCreated, TicketStatusChanged,
)
from backend_core.schemas.workflow import StepResult
from backend_core.services.approval_service import ApprovalService
from backend_core.services.booking_service import BookingService
from handlers.registration import HandlerRegistryFactory

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_lifecycle import _customer_offer
from .test_booking_request import booking_request
from .test_booking_workflow import _prepare
from .test_input_registration import _customer_property
from .test_job_attempt_integration import _claim, _end, _expire_lease, _validation_result
from .test_job_resumption import _finish, _start
from .test_pricing_rules import pricing_data
from .test_request_quote_approval import _decide, _start_approval
from .test_service_rules import catalogue
from .test_ticket import _ticket_events
from .test_worker_integration import _registry, _rows, _seed, build


pytestmark = DISPOSABLE_QUEUE_TESTS


@pytest.fixture
def postgres_engine(fresh_postgres_engine):
    return fresh_postgres_engine


@pytest.mark.parametrize("queue_config", [
    MessagingConfig(),
    MessagingConfig(execution_queue="work", ready_channel="new_work"),
])
def test_idle_worker_wakes_for_confirmation_and_approval_without_another_sweep(
    postgres_engine, build, queue_config, booking_configuration, draft_data, monkeypatch,
):
    worker = build()
    ready, acknowledged = Event(), Queue()
    sweep, acknowledge = worker.poll_once, worker._queue.acknowledge

    def initial_sweep():
        assert sweep()
        ready.set()

    def record(delivery):
        acknowledge(delivery)
        acknowledged.put(delivery.message)

    polls = Mock(side_effect=initial_sweep)
    monkeypatch.setattr(worker, "poll_once", polls)
    monkeypatch.setattr(worker._queue, "acknowledge", record)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.run)
        try:
            assert ready.wait(10)
            draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
            with Session(postgres_engine) as session, session.begin():
                case, args, _ = _prepare(session, booking_configuration, draft_data)
                ticket = BookingService(session, messaging=queue_config).confirm_booking(**args)
                case = replace(case, ticket_id=ticket.id)
            created = acknowledged.get(timeout=10)
            assert isinstance(created, TicketCreated) and created.ticket_id == case.ticket_id
            offer = _customer_offer(postgres_engine, case)
            assert offer.Approval.decision == "pending"
            ApprovalService(partial(Session, postgres_engine), messaging=queue_config).record_quote_decision(
                customer_id=args["customer_id"], ticket_id=case.ticket_id, approval_id=offer.Approval.id,
                quote_id=offer.Quote.id, decision="approved",
            )
            response = acknowledged.get(timeout=10)
            assert isinstance(response, ApprovalDecided) and response.approval_id == offer.Approval.id
            assert _customer_offer(postgres_engine, case).Quote.status == "accepted"
            assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"
            polls.assert_called_once()
        finally:
            worker.stop()
            running.result(timeout=5)


@pytest.mark.parametrize("queue_config", [MessagingConfig(batch_size=2)])
def test_restart_after_ack_failure_archives_invalid_and_skips_completed_work(
    postgres_engine, build, queue_config, monkeypatch, caplog,
):
    case = _seed(postgres_engine, initialised=False)
    message = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=case.ticket_id)
    event = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=case.ticket_id)
    with Session(postgres_engine) as session, session.begin():
        repo = PgmqRepository(session, queue_config)
        bad_id = session.scalar(text("SELECT pgmq.send('pgmq_to_worker', '{}'::jsonb)"))
        original = repo.send(queue_config.execution_queue, message)
        repo.send(queue_config.execution_queue, message)
        repo.send(queue_config.events_queue, event)

    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    handlers = _registry(case, first, second)
    delete = PgmqRepository.delete

    def interrupt(repository, delivery):
        assert delete(repository, delivery)
        if delivery.message_id == original:
            raise RuntimeError("private details")
        return True

    with monkeypatch.context() as patch:
        patch.setattr(PgmqRepository, "delete", interrupt)
        assert not build(handlers).poll_once()
    assert "acknowledgement failed" in caplog.text and "private details" not in caplog.text
    closed = _rows(postgres_engine, case)
    assert closed["states"][-1]["data"]["ticket"]["status"] == "closed"
    with Session(postgres_engine) as session, session.begin():
        assert session.scalars(text("SELECT msg_id FROM pgmq.a_pgmq_to_worker")).all() == [bad_id]
        pending = session.execute(text("SELECT msg_id, read_ct FROM pgmq.q_pgmq_to_worker")).one()
        assert pending.msg_id == original and pending.read_ct == 1
        assert session.scalars(text("SELECT read_ct FROM pgmq.q_pgmq_to_api")).all() == [0] * 4
        session.execute(text("UPDATE pgmq.q_pgmq_to_worker SET vt = clock_timestamp()"))
    assert build(handlers).poll_once()
    with Session(postgres_engine) as session:
        assert session.scalar(text("SELECT count(*) FROM pgmq.q_pgmq_to_worker")) == 0
        assert len(_ticket_events(session, case.ticket_id)) == 4
    assert _rows(postgres_engine, case) == closed
    first.assert_called_once()
    second.assert_called_once()


def test_early_decision_is_picked_up_after_wait_commit_even_without_another_message(
    postgres_engine, build, booking_request,
):
    sessions = partial(Session, postgres_engine)
    with sessions() as session:
        case, started, identity, inputs = _start_approval(session, sessions, booking_request)
        handler = HandlerRegistryFactory(sessions).build().resolve("request_quote_approval")
        result = handler(inputs, identity)
        _decide(session, sessions, case, "approved")
        worker = build()
        before = _rows(postgres_engine, case)
        assert worker.poll_once()
        assert _rows(postgres_engine, case) == before
        with session.begin():
            assert session.scalar(text("SELECT count(*) FROM pgmq.q_pgmq_to_worker")) == 0
            waiting = _finish(session, case, started, result)
            _end(session, case, waiting.state_version)

    assert worker.poll_once()
    assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert _customer_offer(postgres_engine, case).Quote.status == "accepted"


def test_rejected_input_request_does_not_save_a_question_or_event(postgres_engine):
    case = _seed(postgres_engine, wait=True)
    with Session(postgres_engine) as session, session.begin():
        claim = _claim(session, case)
        run = _start(session, case, claim.state_version)
    args = dict(
        ticket_id=case.ticket_id, step_run_id=run.step_run_id, operation_key=run.operation_key, question="Access?",
    )
    with pytest.raises(ProgrammingError), Session(postgres_engine) as session, session.begin():
        StepRunRepository(session, messaging=MessagingConfig(events_queue="missing_events")).request_input(**args)
    with Session(postgres_engine) as session, session.begin():
        requests = StepRunRepository(session)
        with pytest.raises(ValueError, match="active StepRun"):
            requests.request_input(**{**args, "operation_key": "another-operation"})
        _expire_lease(session, case)
        with pytest.raises(ValueError, match="active StepRun"):
            requests.request_input(**args)
        assert session.scalar(select(InputRequest)) is None
        assert _ticket_events(session, case.ticket_id) == []


def test_only_the_current_input_response_can_resume_a_wait_from_the_queue(postgres_engine, build, queue_config):
    case = _seed(postgres_engine, wait=True)
    with Session(postgres_engine) as session, session.begin():
        link = _customer_property(session, case.suffix)
        customer_id = link.customer_id
        session.get(Ticket, case.ticket_id).customer_property_id = link.id

    def ask(inputs, identity):
        if inputs:
            return _validation_result()
        with Session(postgres_engine) as session, session.begin():
            requests = StepRunRepository(session, messaging=queue_config)
            args = dict(ticket_id=identity.ticket_id, step_run_id=identity.step_run_id,
                        operation_key=identity.operation_key, question="Access?")
            request_id = requests.request_input(**args)
            assert requests.request_input(**args) == request_id
            with pytest.raises(ValueError, match="different question"):
                requests.request_input(**{**args, "question": "Another question?"})
        return StepResult(status="waiting")

    first = Mock(side_effect=ask)
    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, first, second))
    assert worker.poll_once()
    waiting = _rows(postgres_engine, case)
    common = dict(schema_version=1, ticket_id=case.ticket_id)
    with Session(postgres_engine) as session, session.begin():
        request = session.scalars(select(InputRequest)).one()
        assert request.step_run_id == waiting["step_runs"][0]["id"] and request.status == "pending"
        request_id = request.id
        event = InputRequestMessage(**common, message_type="input_request", input_request_id=request_id)
        assert _ticket_events(session, case.ticket_id) == [event.model_dump(mode="json")]
        events = TicketEventRepository(session)
        assert events.recipients(event) == [TicketRecipient("customer", customer_id)]
        assert events.recipients(event.model_copy(update={"input_request_id": uuid4()})) == []
        assert events.recipients(event.model_copy(update={"ticket_id": uuid4()})) == []
        request.status = "responded"
        request.response_json = {"answer": "Yes"}
        request.responded_at = session.scalar(select(func.clock_timestamp()))
        assert events.recipients(event) == []
        response = InputResponded(**common, message_type="input_responded", input_request_id=request_id)
        repo = PgmqRepository(session, queue_config)
        repo.send(queue_config.execution_queue, response.model_copy(update={"input_request_id": uuid4()}))
        repo.send(queue_config.execution_queue, ApprovalDecided(
            **common, message_type="approval_decided", approval_id=request_id,
        ))
    assert worker._drain_queue(monotonic() + 10)
    assert _rows(postgres_engine, case) == waiting
    with Session(postgres_engine) as session, session.begin():
        PgmqRepository(session, queue_config).send(queue_config.execution_queue, response)
    assert worker._drain_queue(monotonic() + 10)
    assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert first.call_args.args[0] == {"answer": "Yes"}
    second.assert_called_once()
