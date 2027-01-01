"""Run the manager and its heartbeat against committed, disposable PostgreSQL data."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import ANY, Mock, call
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.workflow import StepResult
from config import WorkerConfig
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from services.input_registration import InputResolverFactory

from .test_job_attempt_integration import (
    _claim, _manual_block, _read_execution_rows, _validation_result,
)
from .test_job_resumption import _custom_case, _finish, _repair, _retry_state, _start


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Real commits require the disposable PostgreSQL cluster",
)


@pytest.fixture
def factory(postgres_engine):
    return lambda: Session(postgres_engine)


def _manager(factory, first, second, *, retry_safe=False, **kwargs):
    registry = HandlerRegistry()
    registry.register("validate_request", first, retry_safe=retry_safe)
    registry.register("generate_quote", second)
    return JobFlowManager(
        factory, registry, worker_id="manager-test", config=WorkerConfig(openai_api_key=""), **kwargs,
    )


def _run(manager, case, version=1, **kwargs):
    return manager.run_job(
        ticket_id=case.ticket_id, job_id=case.job_id, expected_state_version=version, **kwargs,
    )


def _rows(factory, case):
    with factory() as session, session.begin():
        return _read_execution_rows(session, case.ticket_id)


def _candidate(manager, case):
    page = manager.discover_jobs(limit=1, after_ticket_id=UUID(int=case.ticket_id.int - 1))
    return next((c for c in page.candidates if c["ticket_id"] == case.ticket_id), None)


def test_competing_managers_dispatch_only_once(factory):
    with factory() as session, session.begin():
        case = _custom_case(session)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    ready = Barrier(2, timeout=10)

    def compete():
        manager = _manager(factory, first, second)
        candidate = _candidate(manager, case)
        assert candidate is not None
        ready.wait()
        try:
            return manager.run_job(**candidate).status
        except ValueError as error:
            assert "State version mismatch" in str(error)
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        candidates = [pool.submit(compete) for _ in range(2)]
        assert sorted(f.result() for f in candidates) == ["completed", "stale"]

    first.assert_called_once_with({}, ANY)
    second.assert_called_once_with({}, ANY)
    rows = _rows(factory, case)
    assert len(rows["job_attempts"]) == 1 and len(rows["step_runs"]) == 2


@pytest.mark.parametrize("stop", ["declined", "failed"])
def test_definitive_stopping_point_is_released(factory, stop):
    with factory() as session, session.begin():
        case = _custom_case(session)
    first = Mock(return_value=_validation_result(declined=True) if stop == "declined"
                 else StepResult(status="failed"))
    second = Mock()
    manager = _manager(factory, first, second)
    result = _run(manager, case)
    rows = _rows(factory, case)
    attempt, = rows["job_attempts"]
    assert result.state_version == rows["states"][-1]["version"] == 4
    assert attempt["ended_at"] is not None
    assert attempt["status"] == result.status == result.job.status
    if stop == "declined":
        assert result.status == "completed" and result.job.outcome == "declined"
        assert attempt["error_json"] is None
    else:
        assert result.status == "failed"
        assert attempt["error_json"]["code"] == "step_failed"
        assert rows["step_runs"][0]["error_json"]["code"] == "handler_failed"

    with pytest.raises(ValueError, match="State version mismatch"):
        _run(manager, case)
    first.assert_called_once_with({}, ANY)
    second.assert_not_called()
    assert _rows(factory, case) == rows


def test_yield_and_resume_with_the_reserved_response(factory):
    with factory() as session, session.begin():
        case = _custom_case(session, {"type": "input_request", "inputs": [
            {"source": "input_request", "key": "answer", "required": False},
        ]})

    first = Mock(side_effect=[StepResult(status="waiting"), _validation_result()])
    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(factory, first, second, input_resolvers=InputResolverFactory(factory).build())
    waiting = manager.run_job(**_candidate(manager, case))
    previous, = _rows(factory, case)["job_attempts"]
    assert waiting.status == "waiting" and waiting.state_version == 4
    assert previous["status"] == "yielded" and previous["ended_at"] is not None
    assert _candidate(manager, case) is None
    second.assert_not_called()

    response_id = uuid4()
    with factory() as session, session.begin():
        session.add(InputRequest(
            id=response_id, step_run_id=waiting.job.steps[0].step_run_id, question="Access?",
            status="responded", response_json={"answer": "Yes"},
            responded_at=session.scalar(select(func.clock_timestamp())),
        ))
    with pytest.raises(ValueError, match="response"):
        _run(manager, case, 4, expected_previous_attempt_id=previous["id"], wait_response_id=uuid4())
    assert _rows(factory, case)["job_attempts"] == [previous]

    candidate = _candidate(manager, case)
    assert candidate["wait_response_id"] == response_id
    result = manager.run_job(**candidate)
    assert result.status == "completed" and result.state_version == 9
    assert _candidate(manager, case) is None
    assert first.call_args_list == [call({}, ANY), call({"answer": "Yes"}, ANY)]
    second.assert_called_once_with({}, ANY)
    rows = _rows(factory, case)
    old, new = sorted(rows["job_attempts"], key=lambda a: a["attempt_no"])
    assert old == previous and new["status"] == "completed"
    assert new["attempt_no"] == 2 and new["lease_token"] != old["lease_token"]
    runs = [r for r in rows["step_runs"] if r["step_key"] == "validate_request"]
    assert {r["status"] for r in runs} == {"yielded", "completed"}
    assert len({r["operation_key"] for r in runs}) == 1


@pytest.mark.parametrize("retry", [False, True], ids=["between_steps", "authorised_retry"])
def test_claim_after_repair_uses_registered_retry_capability(factory, retry):
    with factory() as session, session.begin():
        case = _custom_case(session, {"recovery": {"policy": "retry", "max_retries": 1}})
        _claim(session, case)
        started = _start(session, case, 2)
        if retry:
            _repair(session, case, started, resolution="step_retry_allowed")
            _retry_state(session, case, started)
        else:
            _finish(session, case, started, _validation_result())
            _repair(session, case)

    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    if retry:
        unsafe = _manager(factory, first, second)
        assert _candidate(unsafe, case) is None
        with pytest.raises(ValueError, match="retry is not permitted"):
            _run(unsafe, case, 4, expected_previous_attempt_id=case.attempt_id)
        first.assert_not_called()
    manager = _manager(factory, first, second, retry_safe=retry)
    candidate = _candidate(manager, case)
    assert candidate["expected_previous_attempt_id"] == case.attempt_id
    result = manager.run_job(**candidate)
    assert result.status == "completed" and result.state_version == (8 if retry else 6)
    assert first.call_count == int(retry)
    second.assert_called_once_with({}, ANY)
    rows = _rows(factory, case)
    old, new = sorted(rows["job_attempts"], key=lambda a: a["attempt_no"])
    assert old["id"] == case.attempt_id and old["recovery_json"] is not None
    assert new["attempt_no"] == 2 and new["status"] == "completed"
    assert {r["operation_key"] for r in rows["step_runs"] if r["step_key"] == "validate_request"} == {
        started.operation_key,
    }


@pytest.mark.parametrize("problem", ["exception", "lost_token", "block"])
def test_interruption_leaves_unconfirmed_work_for_recovery(factory, problem):
    with factory() as session, session.begin():
        case = _custom_case(session)

    def interrupt(inputs, identity):
        if problem == "exception":
            raise RuntimeError("sensitive handler details")
        with factory() as session, session.begin():
            if problem == "block":
                ExecutionBlockRepository(session).set_execution_block(case.ticket_id, _manual_block(session))
            else:
                attempt = session.scalar(select(JobAttempt).where(JobAttempt.job_id == case.job_id))
                attempt.lease_token = uuid4()
        return _validation_result()

    second = Mock()
    manager = _manager(factory, interrupt, second)
    with pytest.raises((RuntimeError, ValueError), match="verified result|Invalid lease token|execution is blocked"):
        _run(manager, case)
    rows = _rows(factory, case)
    attempt, = rows["job_attempts"]
    run, = rows["step_runs"]
    assert attempt["status"] == run["status"] == "running"
    assert attempt["ended_at"] is run["ended_at"] is None
    assert attempt["error_json"] is attempt["recovery_json"] is None
    assert rows["states"][-1]["version"] == 3 and not rows["job_outputs"]
    second.assert_not_called()

    # These committed interruptions must stay out of other tests' polling sweeps after lease expiry.
    if problem != "block":
        with factory() as session, session.begin():
            ExecutionBlockRepository(session).set_execution_block(case.ticket_id, _manual_block(session))
