"""Real PostgreSQL tests for the normal JobAttempt lifecycle.

Use the existing app-role, rollback-isolated db_session fixture. Only new,
synthetic Tickets are written; no handlers, external effects or recovery run.
The seed helpers are also used by the opt-in committed concurrency tests.
"""
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import JobAttemptRepository
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult, WorkflowDefinition

if __package__:
    from .test_step_run_integration import (
        _start_arguments, _finalise_arguments, _validation_result,
        _read_execution_rows, _manual_block,
    )
else:
    from test_step_run_integration import (
        _start_arguments, _finalise_arguments, _validation_result,
        _read_execution_rows, _manual_block,
    )


@dataclass(frozen=True)
class ClaimCase:
    suffix: str
    workflow_id: UUID
    ticket_type_id: UUID
    ticket_id: UUID
    job_id: UUID
    state_id: UUID
    attempt_id: UUID
    lease_token: UUID
    workflow: WorkflowDefinition
    initial_state: StateData

    def next_job(self):
        assert len(self.initial_state.jobs) == 2
        return replace(self, job_id=self.initial_state.jobs[1].id,
                       attempt_id=uuid4(), lease_token=uuid4())


def _new_claim_case(two_jobs=False):
    suffix = uuid4().hex
    workflow_id, ticket_type_id, ticket_id, job_id = (uuid4() for _ in range(4))
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {"key": "validate_request", "type": "function", "handler": "validate_request",
             "outputs": [{"key": "validation_result", "type": "value", "required": True}],
             "transitions": {"valid": "generate_quote", "unsupported_service": "$declined"}},
            {"key": "generate_quote", "type": "function", "handler": "generate_quote"},
        ],
    })
    ids = [job_id, uuid4()] if two_jobs else [job_id]
    initial_state = StateData.model_validate({
        "ticket": {"id": str(ticket_id), "type": f"pytest_attempt_{suffix}",
                   "status": "in_progress"},
        "jobs": [
            {"id": str(jid), "workflow_id": str(workflow_id), "status": "idle",
             "steps": [{"key": step.key, "status": "idle"} for step in workflow.steps]}
            for jid in ids
        ],
        "outputs": {},
    })
    return ClaimCase(suffix, workflow_id, ticket_type_id, ticket_id, job_id,
                     uuid4(), uuid4(), uuid4(), workflow, initial_state)


def _seed_unclaimed_job(session, case):
    """Seed the same entities as the existing StepRun tests, but no Attempt."""
    session.add(Workflow(
        id=case.workflow_id, key=f"pytest_attempt_w_{case.suffix}",
        name="JobAttempt integration workflow", version=1,
        definition=case.workflow.model_dump(mode="json", exclude_none=True), is_active=False,
    ))
    session.flush()
    session.add(TicketType(
        id=case.ticket_type_id, key=case.initial_state.ticket.type,
        name="JobAttempt integration ticket type", version=1, is_active=False,
        job_plan={"jobs": [{"name": f"Job {i + 1}", "workflow_id": str(job.workflow_id)}
                           for i, job in enumerate(case.initial_state.jobs)]},
    ))
    session.flush()
    session.add(Ticket(id=case.ticket_id, ticket_type_id=case.ticket_type_id,
                       customer_property_id=None, request_key=f"pytest_attempt:{case.suffix}",
                       request_json={"bathrooms": 2}))
    session.flush()
    for i, job in enumerate(case.initial_state.jobs):
        session.add(Job(id=job.id, ticket_id=case.ticket_id, workflow_id=job.workflow_id,
                        name=f"Job {i + 1}", creation_key=f"plan:{i}"))
    session.flush()
    session.add(State(id=case.state_id, ticket_id=case.ticket_id,
                      data=case.initial_state.model_dump(mode="json"), version=1))
    session.flush()


@pytest.fixture
def unclaimed_job(db_session, request):
    case = _new_claim_case(two_jobs=getattr(request, "param", False))
    with db_session.begin():
        _seed_unclaimed_job(db_session, case)
    return case


def _ownership(case):
    return dict(ticket_id=case.ticket_id, job_id=case.job_id,
                job_attempt_id=case.attempt_id, lease_token=case.lease_token)


def _claim(session, case, version=1, duration=300):
    return JobAttemptRepository(session).claim_job(
        **_ownership(case), worker_id=f"pytest-{case.suffix}",
        expected_state_version=version, lease_duration_seconds=duration,
    )


def _renew(session, case, duration=600):
    return JobAttemptRepository(session).renew_lease(
        **_ownership(case), lease_duration_seconds=duration,
    )


def _end(session, case, version, error=None):
    return JobAttemptRepository(session).finalise_attempt(
        **_ownership(case), expected_state_version=version, error=error,
    )


def _snapshot(session, case):
    session.expunge_all()
    with session.begin():
        return _read_execution_rows(session, case.ticket_id)


def _assert_rejected(session, case, operation, message, exception=ValueError):
    before = _snapshot(session, case)
    with pytest.raises(exception, match=message):
        with session.begin():
            try:
                operation()
            except exception:
                # Verify no writes were even staged before caller rollback.
                session.flush()
                assert _read_execution_rows(session, case.ticket_id) == before
                raise
    assert _snapshot(session, case) == before


def _assert_only_attempt_changed(before, after, **changes):
    expected = deepcopy(before)
    assert len(expected["job_attempts"]) == len(after["job_attempts"]) == 1
    expected_row = expected["job_attempts"][0]
    expected_row.update(changes)
    # The actual database may maintain updated_at via a trigger.
    if "updated_at" in expected_row:
        expected_row["updated_at"] = after["job_attempts"][0]["updated_at"]
    assert after == expected


def _expire_lease(session, case):
    # No sleeping and no dependence on the Worker's local clock.
    attempt = session.get(JobAttempt, case.attempt_id, populate_existing=True)
    attempt.lease_expires_at = session.scalar(select(func.clock_timestamp()))
    session.flush()


def _finish_steps(session, case, version, stopping="completed"):
    """Drive real StepRunRepository transactions with synthetic StepResults."""
    error = (ErrorData(code="handler_error", message="Synthetic definitive failure.")
             if stopping == "failed" else None)
    first_result = (_validation_result(declined=stopping == "declined")
                    if stopping in ("completed", "declined") else StepResult(status=stopping))
    results = [first_result]
    if stopping == "completed":
        results.append(StepResult(status="completed"))
    for index, result in enumerate(results):
        with session.begin():
            started = StepRunRepository(session).start_step_run(
                **_start_arguments(case, version, index),
            )
        with session.begin():
            finalised = StepRunRepository(session).finalise_step_run(
                **_finalise_arguments(case, started.state_version, started.step_run_id, result),
                error=error,
            )
        version = finalised.state_version
    return finalised, error


def test_claim_job_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    before = _snapshot(db_session, case)
    assert before["job_attempts"] == before["step_runs"] == before["job_outputs"] == []
    with db_session.begin():
        lower = db_session.scalar(select(func.clock_timestamp()))
        claimed = _claim(db_session, case)
        upper = db_session.scalar(select(func.clock_timestamp()))
    after = _snapshot(db_session, case)
    attempt, = after["job_attempts"]
    assert claimed.job_attempt_id == attempt["id"] == case.attempt_id
    assert claimed.job_id == attempt["job_id"] == case.job_id
    assert claimed.attempt_no == attempt["attempt_no"] == 1
    assert claimed.lease_token == attempt["lease_token"] == case.lease_token
    assert claimed.lease_expires_at == attempt["lease_expires_at"]
    assert lower <= attempt["started_at"] <= upper
    assert attempt["lease_expires_at"] - attempt["started_at"] == timedelta(seconds=300)
    assert attempt["worker_id"] == f"pytest-{case.suffix}"
    assert attempt["status"] == "running" and attempt["purpose"] == "execution"
    assert attempt["ended_at"] is None and attempt["error_json"] is None
    saved, = after["states"]
    assert saved["version"] == claimed.state_version == 2
    expected = case.initial_state.model_dump(mode="json")
    expected["jobs"][0]["status"] = "running"
    assert claimed.state_data == StateData.model_validate(saved["data"]) == StateData.model_validate(expected)
    assert after["tickets"] == before["tickets"]
    assert after["step_runs"] == after["job_outputs"] == []


@pytest.mark.parametrize("version,message", [(1, "State version mismatch"), (2, "Job is not idle")])
def test_duplicate_claim_rejected_postgresql(db_session, unclaimed_job, version, message):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
    contender = replace(case, attempt_id=uuid4(), lease_token=uuid4())
    _assert_rejected(db_session, case, lambda: _claim(db_session, contender, version), message)


def test_claim_rollback_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="injected rollback"):
        with db_session.begin():
            claimed = _claim(db_session, case)
            rows = _read_execution_rows(db_session, case.ticket_id)
            assert rows["job_attempts"][0]["id"] == claimed.job_attempt_id
            assert rows["states"][0]["version"] == 2
            raise RuntimeError("injected rollback")
    assert _snapshot(db_session, case) == before
    # Reuse preallocated IDs only after a known rollback, not an ambiguous commit.
    with db_session.begin():
        assert _claim(db_session, case).job_attempt_id == case.attempt_id


@pytest.mark.parametrize("unclaimed_job", [True], indirect=True, ids=["two_jobs"])
def test_next_job_claim_requires_previous_attempt_release_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    successor = case.next_job()
    _assert_rejected(db_session, case, lambda: _claim(db_session, successor), "Previous Jobs are not completed")
    with db_session.begin():
        claimed = _claim(db_session, case)
    finalised, _ = _finish_steps(db_session, case, claimed.state_version)
    version = finalised.state_version
    _assert_rejected(db_session, case, lambda: _claim(db_session, successor, version), "unfinished JobAttempt")
    with db_session.begin():
        assert _end(db_session, case, version).status == "completed"
    with db_session.begin():
        next_claim = _claim(db_session, successor, version)
    rows = _snapshot(db_session, case)
    assert next_claim.state_version == version + 1
    assert [job.status for job in next_claim.state_data.jobs] == ["completed", "running"]
    assert {row["job_id"]: row["status"] for row in rows["job_attempts"]} == {
        case.job_id: "completed", successor.job_id: "running",
    }
    assert len(rows["step_runs"]) == 2 and len(rows["job_outputs"]) == 1


@pytest.mark.parametrize("unclaimed_job", [True], indirect=True, ids=["two_jobs"])
def test_expired_previous_attempt_still_blocks_claim_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    finalised, _ = _finish_steps(db_session, case, claimed.state_version)
    with db_session.begin():
        _expire_lease(db_session, case)
    _assert_rejected(db_session, case,
                     lambda: _claim(db_session, case.next_job(), finalised.state_version),
                     "unfinished JobAttempt")


@pytest.mark.parametrize("unclaimed_job", [True], indirect=True, ids=["two_jobs"])
def test_declined_job_prevents_successor_claim_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    finalised, _ = _finish_steps(db_session, case, claimed.state_version, "declined")
    with db_session.begin():
        assert _end(db_session, case, finalised.state_version).status == "completed"
    _assert_rejected(db_session, case,
                     lambda: _claim(db_session, case.next_job(), finalised.state_version),
                     "Previous Job has declined outcome")


@pytest.mark.parametrize("status", ["running", "failed"], ids=["expired_running", "ended_history"])
def test_idle_job_with_attempt_history_rejected_postgresql(db_session, unclaimed_job, status):
    case = unclaimed_job
    with db_session.begin():
        now = db_session.scalar(select(func.clock_timestamp()))
        # Deliberately inconsistent history, while logical Job stays idle.
        db_session.add(JobAttempt(id=case.attempt_id, job_id=case.job_id, attempt_no=1,
            purpose="execution", status=status, started_at=now-timedelta(minutes=2),
            ended_at=now if status == "failed" else None, worker_id="pytest-anomaly",
            lease_token=case.lease_token, lease_expires_at=now-timedelta(seconds=1), error_json=None))
        db_session.flush()
    contender = replace(case, attempt_id=uuid4(), lease_token=uuid4())
    _assert_rejected(db_session, case, lambda: _claim(db_session, contender),
                     "unfinished JobAttempt" if status == "running" else "existing attempt history")


@pytest.mark.parametrize("duration", [600, 1], ids=["extend", "shorter_noop"])
def test_renew_lease_postgresql(db_session, unclaimed_job, duration):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
    before = _snapshot(db_session, case)
    old_expiry = before["job_attempts"][0]["lease_expires_at"]
    with db_session.begin():
        lower = db_session.scalar(select(func.clock_timestamp()))
        expires = _renew(db_session, case, duration)
        upper = db_session.scalar(select(func.clock_timestamp()))
    after = _snapshot(db_session, case)
    if duration == 1:
        assert expires == old_expiry
        assert after == before
    else:
        assert lower + timedelta(seconds=duration) <= expires <= upper + timedelta(seconds=duration)
        assert expires > old_expiry
        _assert_only_attempt_changed(before, after, lease_expires_at=expires)


def test_renew_rollback_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="injected rollback"):
        with db_session.begin():
            expiry = _renew(db_session, case)
            assert expiry > claimed.lease_expires_at
            assert db_session.scalar(select(JobAttempt.lease_expires_at).where(
                JobAttempt.id == case.attempt_id)) == expiry
            raise RuntimeError("injected rollback")
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("problem", ["wrong_token", "wrong_job", "wrong_attempt", "expired"])
def test_renew_guard_postgresql(db_session, unclaimed_job, problem):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
        if problem == "expired":
            _expire_lease(db_session, case)
    candidate = case
    if problem == "wrong_token":
        candidate = replace(case, lease_token=uuid4())
        exception, message = ValueError, "Invalid lease token"
    elif problem in ("wrong_job", "wrong_attempt"):
        field = "job_id" if problem == "wrong_job" else "attempt_id"
        candidate = replace(case, **{field: uuid4()})
        exception, message = LookupError, "JobAttempt not found for Ticket and Job"
    else:
        exception, message = ValueError, "Execution lease has expired"
    _assert_rejected(db_session, case, lambda: _renew(db_session, candidate), message, exception)


@pytest.mark.parametrize("stopping,logical,execution,run_status", [
    ("completed", "completed", "completed", "completed"),
    ("declined", "completed", "completed", "completed"),
    ("waiting", "waiting", "yielded", "yielded"),
    ("failed", "failed", "failed", "failed"),
])
def test_finalise_attempt_postgresql(db_session, unclaimed_job, stopping, logical, execution, run_status):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    finalised, error = _finish_steps(db_session, case, claimed.state_version, stopping)
    before = _snapshot(db_session, case)
    assert before["job_attempts"][0]["status"] == "running"
    job = finalised.state_data.jobs[0]
    assert job.status == logical
    assert job.outcome == ("declined" if stopping == "declined" else None)
    assert finalised.state_version == (6 if stopping == "completed" else 4)
    assert len(before["step_runs"]) == (2 if stopping == "completed" else 1)
    last = next(step for step in reversed(job.steps) if step.step_run_id is not None)
    run = next(row for row in before["step_runs"] if row["id"] == last.step_run_id)
    assert run["status"] == run_status
    assert len(before["job_outputs"]) == (1 if logical == "completed" else 0)
    with db_session.begin():
        lower = db_session.scalar(select(func.clock_timestamp()))
        ended = _end(db_session, case, finalised.state_version, error)
        upper = db_session.scalar(select(func.clock_timestamp()))
    after = _snapshot(db_session, case)
    assert ended.job_attempt_id == case.attempt_id and ended.job_id == case.job_id
    assert ended.status == execution
    assert lower <= ended.ended_at <= upper and ended.ended_at >= run["ended_at"]
    _assert_only_attempt_changed(before, after, status=execution, ended_at=ended.ended_at,
                                 error_json=error.model_dump(mode="json") if error else None)
    _assert_rejected(db_session, case, lambda: _renew(db_session, case), "JobAttempt is not running")
    _assert_rejected(db_session, case, lambda: _end(db_session, case, finalised.state_version, error),
                     "JobAttempt is not running")


@pytest.mark.parametrize("problem", ["stale_version", "wrong_token", "expired", "missing_error", "unexpected_error"])
def test_finalise_guard_postgresql(db_session, unclaimed_job, problem):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    stopping = "failed" if problem == "missing_error" else "waiting"
    finalised, error = _finish_steps(db_session, case, claimed.state_version, stopping)
    version, candidate = finalised.state_version, case
    if problem == "stale_version":
        version -= 1
        message = "State version mismatch"
    elif problem == "wrong_token":
        candidate = replace(case, lease_token=uuid4())
        message = "Invalid lease token"
    elif problem == "expired":
        with db_session.begin():
            _expire_lease(db_session, case)
        message = "Execution lease has expired"
    elif problem == "missing_error":
        error = None
        message = "Failed attempts require ErrorData"
    else:
        error = ErrorData(code="handler_error", message="Not a failed attempt.")
        message = "ErrorData is only allowed for failed attempts"
    _assert_rejected(db_session, case, lambda: _end(db_session, candidate, version, error), message)


def test_finalise_requires_stopping_point_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    _assert_rejected(db_session, case, lambda: _end(db_session, case, claimed.state_version),
                     "Job has not reached a normal finalisation point")


def test_finalise_rejects_unfinished_run_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
        started = StepRunRepository(db_session).start_step_run(**_start_arguments(case, claimed.state_version))
        # Inject valid JSON with an inconsistent stopping point, without
        # ending the actual running StepRun. The history guard must catch it.
        state = db_session.get(State, case.state_id)
        data = deepcopy(state.data)
        data["jobs"][0]["status"] = data["jobs"][0]["steps"][0]["status"] = "waiting"
        state.data = StateData.model_validate(data).model_dump(mode="json")
        state.version += 1
        version = state.version
        db_session.flush()
        assert db_session.get(StepRun, started.step_run_id).status == "running"
    _assert_rejected(db_session, case, lambda: _end(db_session, case, version), "unfinished StepRun")


def test_finalise_rollback_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
    finalised, error = _finish_steps(db_session, case, claimed.state_version, "waiting")
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="injected rollback"):
        with db_session.begin():
            ended = _end(db_session, case, finalised.state_version, error)
            assert ended.status == db_session.scalar(select(JobAttempt.status).where(
                JobAttempt.id == case.attempt_id)) == "yielded"
            raise RuntimeError("injected rollback")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        assert _end(db_session, case, finalised.state_version).status == "yielded"


def test_step_and_attempt_finalisation_rollback_together_postgresql(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        claimed = _claim(db_session, case)
        started = StepRunRepository(db_session).start_step_run(**_start_arguments(case, claimed.state_version))
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="injected rollback"):
        with db_session.begin():
            finalised = StepRunRepository(db_session).finalise_step_run(**_finalise_arguments(
                case, started.state_version, started.step_run_id, _validation_result(declined=True)))
            assert _end(db_session, case, finalised.state_version).status == "completed"
            rows = _read_execution_rows(db_session, case.ticket_id)
            assert rows["job_attempts"][0]["status"] == rows["step_runs"][0]["status"] == "completed"
            assert len(rows["job_outputs"]) == 1
            assert rows["states"][0]["version"] == started.state_version + 1
            raise RuntimeError("injected rollback")
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("operation", ["claim", "renew", "finalise"])
@pytest.mark.parametrize("malformed", [False, True], ids=["valid_block", "malformed_block"])
def test_attempt_execution_block_guard_postgresql(db_session, unclaimed_job, operation, malformed):
    case = unclaimed_job
    version = 1
    if operation != "claim":
        with db_session.begin():
            version = _claim(db_session, case).state_version
    if operation == "finalise":
        finalised, _ = _finish_steps(db_session, case, version, "waiting")
        version = finalised.state_version
    with db_session.begin():
        if malformed:
            db_session.get(Ticket, case.ticket_id).execution_block = {}
            db_session.flush()
        else:
            ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
    action = {"claim": lambda: _claim(db_session, case, version),
              "renew": lambda: _renew(db_session, case),
              "finalise": lambda: _end(db_session, case, version)}[operation]
    _assert_rejected(db_session, case, action, "Ticket execution is blocked")


@pytest.mark.parametrize("operation", ["renew", "finalise"])
def test_reconciliation_attempt_guard_postgresql(db_session, unclaimed_job, operation):
    case = unclaimed_job
    # Seed purpose from creation. Normal repository operations must never
    # mutate it, and a valid lease alone grants no normal execution authority.
    with db_session.begin():
        now = db_session.scalar(select(func.clock_timestamp()))
        db_session.add(JobAttempt(id=case.attempt_id, job_id=case.job_id, attempt_no=1,
            purpose="reconciliation", status="running", started_at=now, ended_at=None,
            worker_id="pytest-reconciliation", lease_token=case.lease_token,
            lease_expires_at=now+timedelta(minutes=5), error_json=None))
        db_session.flush()
        state = db_session.get(State, case.state_id)
        data = deepcopy(state.data)
        data["jobs"][0]["status"] = "running"
        if operation == "finalise":
            run_id = uuid4()
            db_session.add(StepRun(id=run_id, job_attempt_id=case.attempt_id,
                step_key=case.workflow.steps[0].key, status="yielded", outcome=None,
                operation_key=f"{case.job_id}:{case.workflow.steps[0].key}", started_at=now,
                ended_at=now, error_json=None))
            db_session.flush()
            data["jobs"][0]["status"] = "waiting"
            data["jobs"][0]["steps"][0].update(status="waiting", step_run_id=str(run_id))
        state.data = StateData.model_validate(data).model_dump(mode="json")
        state.version += 1
        version = state.version
        db_session.flush()
    action = (lambda: _renew(db_session, case)) if operation == "renew" else (
        lambda: _end(db_session, case, version))
    _assert_rejected(db_session, case, action, "JobAttempt purpose is not execution")
