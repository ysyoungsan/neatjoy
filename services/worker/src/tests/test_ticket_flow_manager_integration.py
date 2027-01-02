"""Run whole Ticket lifecycles on disposable PostgreSQL with synthetic handlers."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import ANY, Mock
from uuid import UUID

import pytest
from sqlalchemy.orm import Session

from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.workflow import StepResult
from config import WorkerConfig
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from managers.ticket_flow_manager import TicketFlowManager

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_job_attempt_integration import _manual_block, _validation_result
from .test_job_flow_manager_integration import _manager, _rows
from .test_ticket import _accept


pytestmark = DISPOSABLE_QUEUE_TESTS


@pytest.fixture
def factory(postgres_engine):
    return lambda: Session(postgres_engine)


@pytest.fixture
def ticket(factory):
    with factory() as session, session.begin():
        case, _ = _accept(session)
        return case


def _discover(manager, ticket):
    page = manager.discover_tickets(limit=1, after_ticket_id=UUID(int=ticket.ticket_id.int - 1))
    return next((c for c in page.candidates if c.ticket_id == ticket.ticket_id), None)


@pytest.mark.parametrize("reason", ["completed", "declined"])
def test_new_ticket_runs_to_committed_closure_in_one_call(factory, ticket, reason):
    first = Mock(return_value=_validation_result(declined=reason == "declined"))
    second = Mock(return_value=StepResult(status="completed"))
    manager = TicketFlowManager(_manager(factory, first, second))
    assert _discover(manager, ticket).action == "initialise"
    assert not _rows(factory, ticket)["states"]

    result = manager.run_ticket(ticket.ticket_id)
    rows = _rows(factory, ticket)
    states = rows["states"]
    assert states[0]["version"] == 1 and states[0]["data"]["ticket"]["status"] == "open"
    assert states[-2]["data"]["ticket"]["status"] == "in_progress"
    assert states[-1]["data"]["ticket"]["status"] == result.disposition == "closed"
    assert states[-1]["data"]["ticket"]["closure_reason"] == result.closure_reason == reason
    assert states[-1]["version"] == result.state_version
    assert all(a["ended_at"] is not None for a in rows["job_attempts"])
    if reason == "completed":
        assert first.call_count == second.call_count == 2
    else:
        first.assert_called_once_with({}, ANY)
        second.assert_not_called()
        assert states[-1]["data"]["jobs"][1]["status"] == "idle"
    assert _discover(manager, ticket) is None
    assert manager.run_ticket(ticket.ticket_id).disposition == "no_work"
    assert _rows(factory, ticket) == rows


def test_missing_handlers_and_late_block_leave_ticket_unclaimed(factory, ticket):
    empty = TicketFlowManager(JobFlowManager(
        factory, HandlerRegistry(), worker_id="empty", config=WorkerConfig(openai_api_key=""),
    ))
    assert empty.run_ticket(ticket.ticket_id).disposition == "no_work"
    assert _discover(empty, ticket) is None
    state, = _rows(factory, ticket)["states"]
    assert state["data"]["ticket"]["status"] == "open"

    first, second = Mock(), Mock()
    manager = TicketFlowManager(_manager(factory, first, second))
    candidate = _discover(manager, ticket)
    assert candidate.action == "execute"
    with factory() as session, session.begin():
        ExecutionBlockRepository(session).set_execution_block(ticket.ticket_id, _manual_block(session))
    assert manager.run_ticket(candidate.ticket_id).disposition == "no_work"
    assert not _rows(factory, ticket)["job_attempts"]
    first.assert_not_called()


def test_restart_after_shutdown_continues_only_the_next_job(factory, ticket):
    stop = Event()

    def request_stop(inputs, identity):
        stop.set()
        return _validation_result()

    second = Mock(return_value=StepResult(status="completed"))
    manager = TicketFlowManager(_manager(factory, request_stop, second))
    assert manager.run_ticket(ticket.ticket_id, should_stop=stop.is_set).disposition == "no_work"
    attempt, = _rows(factory, ticket)["job_attempts"]
    assert attempt["status"] == "completed"
    first = Mock(return_value=_validation_result())
    restarted = TicketFlowManager(_manager(factory, first, second))
    assert restarted.run_ticket(ticket.ticket_id).disposition == "closed"
    first.assert_called_once_with({}, ANY)
    assert second.call_count == 2


def test_concurrent_managers_initialise_execute_and_close_once(factory, ticket):
    ready = Barrier(2, timeout=15)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))

    def compete():
        jobs = _manager(factory, first, second)
        discover = jobs.discover_ticket

        def race(ticket_id):
            candidate = discover(ticket_id)
            if candidate is not None and candidate.action == "initialise":
                ready.wait()
            return candidate

        jobs.discover_ticket = race
        return TicketFlowManager(jobs).run_ticket(ticket.ticket_id).disposition

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        dispositions = {f.result(timeout=30) for f in futures}
    assert "closed" in dispositions and dispositions <= {"closed", "no_work"}
    rows = _rows(factory, ticket)
    assert len(rows["job_attempts"]) == 2 and len(rows["step_runs"]) == 4
    assert first.call_count == second.call_count == 2
    assert [s["data"]["ticket"]["status"] for s in rows["states"]] == (
        ["open"] + ["in_progress"] * 10 + ["closed"]
    )
