"""Exercise nested TicketFlow and JobFlow against committed PostgreSQL snapshots."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock, call
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models.input_request import InputRequest
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.workflow import StepResult
from executors.step_executor import MISSING_INPUT
from flows.ticket_flow import TicketFlow

from .test_job_attempt_integration import _claim, _manual_block, _validation_result
from .test_job_flow_manager_integration import _manager, _rows
from .test_job_resumption import _custom_case, _finish, _repair, _start
from .test_ticket import _accept, _initialise, disposable


pytestmark = disposable


@pytest.fixture
def factory(postgres_engine):
    return lambda: Session(postgres_engine)


@pytest.fixture
def ticket(factory):
    with factory() as session, session.begin():
        case, _ = _accept(session)
        return _initialise(session, case)


def test_only_the_requested_ticket_is_considered(factory, ticket):
    first, second = Mock(), Mock()
    manager = _manager(factory, first, second)
    with factory() as session, session.begin():
        new, _ = _accept(session)
        ExecutionBlockRepository(session).set_execution_block(ticket.ticket_id, _manual_block(session))

    assert TicketFlow(new.ticket_id, manager).kickoff().disposition == "initialise"
    assert _rows(factory, new)["states"] == []
    for target in (ticket.ticket_id, UUID(int=0)):
        assert TicketFlow(target, manager).kickoff().disposition == "no_work"
    assert not _rows(factory, ticket)["job_attempts"]
    first.assert_not_called()
    second.assert_not_called()


@pytest.mark.parametrize("outcome", ["declined", "failed"])
def test_terminal_job_never_starts_successor_or_writes_closure(factory, ticket, outcome):
    first = Mock(return_value=(
        _validation_result(declined=True) if outcome == "declined" else StepResult(status="failed")
    ))
    second = Mock()
    manager = _manager(factory, first, second)
    result = TicketFlow(ticket.ticket_id, manager).kickoff()
    if outcome == "declined":
        assert (result.disposition, result.closure_reason) == ("finalise", "declined")
    else:
        assert result.disposition == "failed" and result.closure_reason is None

    rows = _rows(factory, ticket)
    attempt, = rows["job_attempts"]
    assert attempt["job_id"] == ticket.job_id and attempt["ended_at"] is not None
    state = rows["states"][-1]
    assert state["version"] == result.state_version
    assert state["data"]["ticket"]["status"] == "in_progress"
    assert state["data"]["jobs"][1]["status"] == "idle"
    first.assert_called_once_with({})
    second.assert_not_called()


def test_fresh_flow_resumes_only_after_exact_input_response(factory):
    with factory() as session, session.begin():
        case = _custom_case(session, {"type": "input_request", "inputs": [
            {"source": "input_request", "key": "answer", "required": False},
        ]})

    def answer(key, context):
        if context.wait_response_id is None:
            return MISSING_INPUT
        with factory() as session:
            return session.get(InputRequest, context.wait_response_id).response_json[key]

    first = Mock(side_effect=[StepResult(status="waiting"), _validation_result()])
    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(factory, first, second, input_resolvers={"input_request": answer})
    assert TicketFlow(case.ticket_id, manager).kickoff().disposition == "waiting"
    waiting = _rows(factory, case)
    assert TicketFlow(case.ticket_id, manager).kickoff().disposition == "no_work"
    assert _rows(factory, case) == waiting

    with factory() as session, session.begin():
        session.add(InputRequest(
            step_run_id=waiting["step_runs"][0]["id"], question="Access?", status="responded",
            response_json={"answer": "Yes"}, responded_at=session.scalar(select(func.clock_timestamp())),
        ))
    result = TicketFlow(case.ticket_id, manager).kickoff()
    assert result.disposition == "finalise" and result.closure_reason == "completed"
    assert first.call_args_list == [call({}), call({"answer": "Yes"})]
    second.assert_called_once_with({})


def test_repair_resumes_interrupted_job_then_runs_successor(factory, ticket):
    with factory() as session, session.begin():
        _claim(session, ticket)
        _finish(session, ticket, _start(session, ticket, 2), _validation_result())
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(factory, first, second)
    assert TicketFlow(ticket.ticket_id, manager).kickoff().disposition == "no_work"
    with factory() as session, session.begin():
        _repair(session, ticket)
    result = TicketFlow(ticket.ticket_id, manager).kickoff()
    assert result.closure_reason == "completed"
    first.assert_called_once_with({})  # Only the successor needs the first Step.
    assert second.call_count == 2
    attempts = _rows(factory, ticket)["job_attempts"]
    assert len(attempts) == 3 and sum(a["status"] == "completed" for a in attempts) == 2


def test_stop_drains_claimed_job_and_restart_continues_next_job(factory, ticket):
    stop = Event()

    def request_stop(inputs):
        stop.set()
        return _validation_result()

    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(factory, request_stop, second)
    result = TicketFlow(ticket.ticket_id, manager, should_stop=stop.is_set).kickoff()
    assert result.disposition == "no_work"
    attempt, = _rows(factory, ticket)["job_attempts"]
    assert attempt["status"] == "completed" and attempt["job_id"] == ticket.job_id
    assert TicketFlow(ticket.ticket_id, manager).kickoff().closure_reason == "completed"
    assert second.call_count == 2


def test_block_between_jobs_prevents_immediate_successor(factory, ticket):
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(factory, first, second)
    run_job = manager.run_job

    def block_after_release(**candidate):
        result = run_job(**candidate)
        with factory() as session, session.begin():
            ExecutionBlockRepository(session).set_execution_block(ticket.ticket_id, _manual_block(session))
        return result

    manager.run_job = block_after_release
    assert TicketFlow(ticket.ticket_id, manager).kickoff().disposition == "no_work"
    attempt, = _rows(factory, ticket)["job_attempts"]
    assert attempt["job_id"] == ticket.job_id and attempt["status"] == "completed"
    first.assert_called_once_with({})
    second.assert_called_once_with({})


def test_competing_flows_dispatch_each_job_once(factory, ticket):
    ready = Barrier(2, timeout=15)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))

    def start_flow():
        manager = _manager(factory, first, second)
        run_job = manager.run_job

        def race(**candidate):
            if candidate["job_id"] == ticket.job_id:
                ready.wait()
            return run_job(**candidate)

        manager.run_job = race
        return TicketFlow(ticket.ticket_id, manager).kickoff().disposition

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(start_flow) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in futures) == ["finalise", "no_work"]
    assert first.call_count == second.call_count == 2
    assert len(_rows(factory, ticket)["job_attempts"]) == 2
