"""Run the actual CrewAI loop, StepExecutor and repositories on PostgreSQL."""

import os
from dataclasses import replace
from datetime import timedelta
from unittest.mock import ANY, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.state import State
from backend_core.db.models.ticket import Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult
from executors.step_executor import StepExecutor
from flows.job_flow import JobFlow
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from schemas import StepIdentity
from services.input_resolvers import OutputInputResolver
from services.lease_renewal import LeaseRenewalError
from services.step_execution import StepExecutionService

from .test_job_attempt_integration import (
    _claim, _end, _expire_lease, _manual_block, _new_claim_case, _read_execution_rows,
    _seed_unclaimed_job, _snapshot, _validation_result, unclaimed_job,
)
from .test_job_resumption import (
    _custom_case, _finish, _input_wait, _next, _repair, _resume, _retry_state, _start,
)


def _flow(session, claim, first, second, *, resolvers=None, health=None):
    # Separate short Sessions share only the rollback fixture's outer connection.
    connection = session.get_bind()

    def factory():
        return Session(bind=connection, join_transaction_mode="create_savepoint")

    registry = HandlerRegistry()
    registry.register("validate_request", first)
    registry.register("generate_quote", second)
    execution = StepExecutionService(
        factory, claim, StepExecutor(registry, resolvers), assert_healthy=health or Mock(),
    )
    return JobFlow(execution=execution)


def _check_saved(session, case, result):
    rows = _snapshot(session, case)
    latest = rows["states"][-1]
    assert result.state_version == latest["version"]
    saved = StateData.model_validate(latest["data"])
    assert result.job == next(j for j in saved.jobs if j.id == case.job_id)
    assert {s.step_run_id for s in result.job.steps if s.step_run_id} <= {
        row["id"] for row in rows["step_runs"]
    }
    return rows


@pytest.mark.parametrize("stop", ["completed", "declined", "waiting", "failed", "skip"])
def test_flow_persists_each_transition_and_stops(db_session, stop):
    with db_session.begin():
        case = _custom_case(db_session, {"transitions": {
            "valid": "generate_quote", "unsupported_service": "$declined", "done": "$completed",
        }})
        claim = _claim(db_session, case)

    first_result = _validation_result(declined=stop == "declined")
    if stop == "skip":
        first_result = first_result.model_copy(update={"outcome": "done"})
    first = Mock(return_value=first_result)
    second = Mock(return_value=StepResult(status=stop) if stop in ("completed", "waiting", "failed") else None)
    result = _flow(db_session, claim, first, second).kickoff()
    first.assert_called_once_with({}, ANY)
    rows = _check_saved(db_session, case, result)
    assert result.job.outcome == ("declined" if stop == "declined" else None)
    assert rows["job_attempts"][0]["status"] == "running"
    assert len(rows["job_outputs"]) == 1
    output = rows["job_outputs"][0]
    assert output["produced_by_step_run_id"] == result.job.steps[0].step_run_id
    assert [s["version"] for s in rows["states"]] == list(range(1, result.state_version + 1))
    assert rows["states"][2]["data"]["outputs"] == {}
    assert rows["states"][3]["data"]["outputs"] == {"validation_result": str(output["id"])}
    if stop in ("skip", "declined"):
        second.assert_not_called()
        assert result.status == "completed" and result.state_version == 4
        assert result.job.steps[1].status == ("skipped" if stop == "skip" else "idle")
    else:
        second.assert_called_once_with({}, ANY)
        assert result.status == stop and result.state_version == 6
        run = next(r for r in rows["step_runs"] if r["step_key"] == "generate_quote")
        assert run["status"] == ("yielded" if stop == "waiting" else stop)
        if stop == "failed":
            assert run["error_json"]["code"] == "handler_failed"

    # A manager restart before release sees the saved result, including waits.
    assert _flow(db_session, claim, first, second).kickoff() == result
    assert _snapshot(db_session, case) == rows
    with db_session.begin():
        error = ErrorData(code="handler_failed", message="Step failed.") if stop == "failed" else None
        _end(db_session, case, result.state_version, error)


def test_fresh_flow_continues_latest_snapshot_with_persisted_output(db_session):
    with db_session.begin():
        case = _custom_case(db_session, second={"inputs": [{"key": "validation_result", "source": "output"}]})
        claim = _claim(db_session, case)
        started = _start(db_session, case, claim.state_version)
        persisted = _finish(db_session, case, started, _validation_result())
    assert claim.state_version == 2 and persisted.state_version == 4
    output_id = persisted.state_data.outputs["validation_result"]

    def load_output(record_id):
        with Session(db_session.get_bind(), join_transaction_mode="create_savepoint") as reader:
            return reader.get(JobOutput, record_id)

    resolver = Mock(wraps=OutputInputResolver(load_output, Mock(), Mock()))
    first = Mock()
    second = Mock(return_value=StepResult(status="completed"))
    flow = _flow(db_session, claim, first, second, resolvers={"output": resolver})
    result = flow.kickoff()
    first.assert_not_called()
    second.assert_called_once_with({"validation_result": {"valid": True}}, resolver.call_args.args[1].identity)
    key, context = resolver.call_args.args
    assert key == "validation_result" and context.state_data.outputs[key] == output_id
    assert context.state_version == 5 and context.job.steps[1].status == "running"
    assert context.job.steps[1].step_run_id == result.job.steps[1].step_run_id
    assert result.job.steps[0].step_run_id == started.step_run_id
    assert context.operation_key == f"{case.job_id}:generate_quote"
    assert context.wait_response_id is None
    assert len(_check_saved(db_session, case, result)["step_runs"]) == 2


def test_business_resume_passes_reserved_response_only_to_waiting_step(db_session):
    with db_session.begin():
        case = _custom_case(db_session, {"type": "input_request", "inputs": [
            {"key": "answer", "source": "input_request"},
        ]}, {"inputs": [{"key": "current", "source": "state"}]})
        response_id = _input_wait(db_session, case)
        resumed = _next(case)
        claim = _resume(db_session, resumed, case.attempt_id, 4, response_id)
    answer = Mock(return_value="yes")
    state = Mock(return_value="current")
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    result = _flow(db_session, claim, first, second, resolvers={
        "input_request": answer, "state": state,
    }).kickoff()
    first.assert_called_once_with({"answer": "yes"}, answer.call_args.args[1].identity)
    second.assert_called_once_with({"current": "current"}, state.call_args.args[1].identity)
    assert answer.call_args.args[1].wait_response_id == response_id
    assert state.call_args.args[1].wait_response_id is None
    rows = _check_saved(db_session, case, result)
    assert result.status == "completed" and result.state_version == 9
    assert len(rows["job_attempts"]) == 2 and len(rows["step_runs"]) == 3
    original = next(r for r in rows["step_runs"] if r["job_attempt_id"] == case.attempt_id)
    assert original["status"] == "yielded" and original["id"] != result.job.steps[0].step_run_id
    assert original["operation_key"] == answer.call_args.args[1].operation_key


@pytest.mark.parametrize("retry", [False, True], ids=["between_steps", "authorised_retry"])
def test_repaired_job_uses_normal_flow(db_session, retry):
    with db_session.begin():
        case = _custom_case(db_session, {"recovery": {"policy": "retry", "max_retries": 1}})
        _claim(db_session, case)
        started = _start(db_session, case, 2)
        if retry:
            _repair(db_session, case, started, resolution="step_retry_allowed")
            _retry_state(db_session, case, started)
        else:
            _finish(db_session, case, started, _validation_result())
            _repair(db_session, case)
        resumed = _next(case)
        claim = _resume(db_session, resumed, case.attempt_id, 4, supports_retry=lambda key: True)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    result = _flow(db_session, claim, first, second).kickoff()
    assert first.call_count == int(retry)
    second.assert_called_once_with({}, ANY)
    rows = _check_saved(db_session, case, result)
    assert result.status == "completed" and result.state_version == (8 if retry else 6)
    assert len(rows["job_attempts"]) == 2
    original = next(run for run in rows["step_runs"] if run["id"] == started.step_run_id)
    assert original["status"] == ("failed" if retry else "completed")
    assert (result.job.steps[0].step_run_id == started.step_run_id) == (not retry)
    if retry:
        first.assert_called_once_with({}, StepIdentity(
            ticket_id=case.ticket_id, job_id=case.job_id, job_attempt_id=resumed.attempt_id,
            step_run_id=result.job.steps[0].step_run_id, step_key=original["step_key"],
            operation_key=original["operation_key"],
        ))
    with db_session.begin():
        assert _end(db_session, resumed, result.state_version).status == "completed"


def test_running_step_is_never_dispatched_again(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claim = _claim(db_session, case)
        started = _start(db_session, case, 2)
    first, second = Mock(), Mock()
    result = _flow(db_session, claim, first, second).kickoff()
    assert result.status == "recovery_required" and result.state_version == 3
    assert result.job.steps[0].step_run_id == started.step_run_id
    assert len(_check_saved(db_session, case, result)["step_runs"]) == 1
    first.assert_not_called()
    second.assert_not_called()


@pytest.mark.parametrize("completed", [False, True])
def test_newer_snapshot_cannot_hide_an_existing_run(db_session, unclaimed_job, completed):
    case = unclaimed_job
    with db_session.begin():
        claim = _claim(db_session, case)
        started = _start(db_session, case, claim.state_version)
        if completed:
            _finish(db_session, case, started, _validation_result())
        # Simulate a bad writer copying the claim's idle Step over newer progress.
        db_session.add(State(ticket_id=case.ticket_id, version=5 if completed else 4,
                             data=claim.state_data.model_dump(mode="json")))

    before = _snapshot(db_session, case)
    handler = Mock()
    with pytest.raises(ValueError, match="does not match this Attempt"):
        _flow(db_session, claim, handler, handler).kickoff()
    handler.assert_not_called()
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("problem,message", [
    ("expired", "lease has expired"), ("block", "execution is blocked"),
    ("token", "Invalid lease token"), ("number", "number mismatch"),
    ("future", "precedes the claim"), ("ended", "not running"),
])
def test_unusable_claim_cannot_dispatch(db_session, unclaimed_job, problem, message):
    case = unclaimed_job
    with db_session.begin():
        claim = _claim(db_session, case)
        if problem == "expired":
            _expire_lease(db_session, case)
        elif problem == "block":
            ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
        elif problem == "token":
            claim = replace(claim, lease_token=uuid4())
        elif problem == "number":
            claim = replace(claim, attempt_no=2)
        elif problem == "future":
            claim = replace(claim, state_version=3)
        elif problem == "ended":
            _repair(db_session, case)
    before = _snapshot(db_session, case)
    handler = Mock()
    with pytest.raises(ValueError, match=message):
        _flow(db_session, claim, handler, handler).kickoff()
    handler.assert_not_called()
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("problem", ["exception", "lost_heartbeat", "lost_token"])
def test_unconfirmed_result_stops_with_running_record(db_session, unclaimed_job, problem):
    case = unclaimed_job
    with db_session.begin():
        claim = _claim(db_session, case)
    health = Mock()

    def handler(inputs, identity):
        if problem == "exception":
            raise RuntimeError("sensitive exception details")
        if problem == "lost_heartbeat":
            health.side_effect = LeaseRenewalError("heartbeat lost")
        if problem == "lost_token":
            with db_session.begin():
                db_session.get(JobAttempt, case.attempt_id).lease_token = uuid4()
        return _validation_result()

    second = Mock()
    with pytest.raises((RuntimeError, ValueError), match="verified result|heartbeat lost|Invalid lease token"):
        _flow(db_session, claim, handler, second, health=health).kickoff()
    second.assert_not_called()
    rows = _snapshot(db_session, case)
    assert len(rows["states"]) == 3 and not rows["job_outputs"]
    run, = rows["step_runs"]
    assert run["status"] == "running" and run["ended_at"] is None
    assert StateData.model_validate(rows["states"][-1]["data"]).jobs[0].steps[0].step_run_id == run["id"]


@pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Real commits require the disposable PostgreSQL cluster",
)
def test_handlers_observe_committed_progress_without_execution_locks(postgres_engine, monkeypatch):
    monkeypatch.setenv("WORKER_LEASE_DURATION_SECONDS", "90")
    monkeypatch.setenv("WORKER_RENEWAL_INTERVAL_SECONDS", "20")
    monkeypatch.setenv("WORKER_DATABASE_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("WORKER_LIFECYCLE_TIMEOUT_SECONDS", "8")

    def factory():
        return Session(postgres_engine)

    case = _new_claim_case()
    with factory() as session, session.begin():
        _seed_unclaimed_job(session, case)

    observations = []

    def observe(identity):
        with factory() as reader, reader.begin():
            reader.execute(select(Ticket.id).where(Ticket.id == case.ticket_id).with_for_update(nowait=True))
            rows = _read_execution_rows(reader, case.ticket_id)
            attempt, = rows["job_attempts"]
            current, = (run for run in rows["step_runs"] if run["status"] == "running")
            assert identity == StepIdentity(
                ticket_id=case.ticket_id, job_id=case.job_id, job_attempt_id=attempt["id"],
                step_run_id=current["id"], step_key=current["step_key"], operation_key=current["operation_key"],
            )
            original_expiry = attempt["started_at"] + timedelta(seconds=90)
            observations.append((
                rows["states"][-1]["version"],
                attempt["status"],
                attempt["lease_expires_at"] > original_expiry,
                {run["step_key"]: run["status"] for run in rows["step_runs"]},
                len(rows["job_outputs"]),
            ))

    def validate(inputs, identity):
        observe(identity)
        return _validation_result()

    def quote(inputs, identity):
        observe(identity)
        return StepResult(status="completed")

    registry = HandlerRegistry()
    registry.register("validate_request", validate)
    registry.register("generate_quote", quote)
    result = JobFlowManager(factory, registry, worker_id="observer-test").run_job(
        ticket_id=case.ticket_id, job_id=case.job_id, expected_state_version=1,
    )

    assert observations == [
        (3, "running", True, {"validate_request": "running"}, 0),
        (5, "running", True, {"validate_request": "completed", "generate_quote": "running"}, 1),
    ]
    assert result.state_version == 6 and result.status == "completed"
    with factory() as session, session.begin():
        rows = _read_execution_rows(session, case.ticket_id)
        attempt, = rows["job_attempts"]
        assert attempt["worker_id"] == "observer-test"
        assert attempt["status"] == "completed" and attempt["ended_at"] is not None
        assert rows["states"][-1]["version"] == result.state_version
