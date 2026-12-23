"""First-claim unit tests: real contracts and SQL, mocked Session.

PostgreSQL lock contention, uniqueness and transaction rollback need real DB
integration tests. No handler execution or recovery is performed here.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.job_attempt import ClaimedJobAttempt, JobAttemptRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import WorkflowDefinition


@pytest.fixture
def claim_case():
    ticket_id, job_id, workflow_id, previous_id, future_id = (uuid4() for _ in range(5))
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {"key": "validate_request", "type": "function", "handler": "validate_request"},
            {"key": "generate_quote", "type": "function", "handler": "generate_quote"},
        ],
    })
    steps = [{"key": s.key, "status": "idle"} for s in workflow.steps]
    state = SimpleNamespace(version=5, data={
        "ticket": {"id": str(ticket_id), "type": "booking", "status": "in_progress"},
        "jobs": [
            {"id": str(previous_id), "workflow_id": str(workflow_id), "status": "completed",
             "steps": [{"key": "prior", "status": "completed", "step_run_id": str(uuid4())}]},
            {"id": str(job_id), "workflow_id": str(workflow_id), "status": "idle", "steps": deepcopy(steps)},
            {"id": str(future_id), "workflow_id": str(workflow_id), "status": "idle", "steps": deepcopy(steps)},
        ],
        "outputs": {"previous_output": str(uuid4())},
    })
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    plan = Mock()
    plan.all.return_value = [(previous_id, workflow_id), (job_id, workflow_id), (future_id, workflow_id)]
    conflicts = Mock()
    conflicts.all.return_value = []
    workflow_record = SimpleNamespace(definition=workflow.model_dump(mode="json"))
    session = Mock(spec=Session)
    session.in_transaction.return_value = True
    session.scalar.side_effect = [False, state, None, now]
    session.execute.side_effect = [plan, conflicts]
    session.get.return_value = workflow_record
    return SimpleNamespace(
        repository=JobAttemptRepository(session), session=session, state=state,
        workflow=workflow, workflow_record=workflow_record, now=now,
        plan=plan, conflicts=conflicts, previous_id=previous_id, future_id=future_id,
        args={"ticket_id": ticket_id, "job_id": job_id, "job_attempt_id": uuid4(),
              "lease_token": uuid4(), "worker_id": "pytest-worker", "expected_state_version": 5,
              "lease_duration_seconds": 60},
    )


def reject(case, exception, message):
    before = deepcopy(case.state.data)
    version = case.state.version
    with pytest.raises(exception, match=message):
        case.repository.claim_job(**case.args)
    assert case.state.data == before
    assert case.state.version == version
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def sql(query):
    return str(query.compile(dialect=postgresql.dialect())).upper()


@pytest.mark.parametrize("first_job", [True, False], ids=["first_job", "after_completed_job"])
def test_claim_job(claim_case, first_job):
    case = claim_case
    if first_job:
        # Remove the completed predecessor from both State and the DB plan.
        case.state.data["jobs"].pop(0)
        case.plan.all.return_value.pop(0)
        case.state.data["outputs"] = {}
    before = StateData.model_validate(case.state.data)
    result = case.repository.claim_job(**case.args)
    assert isinstance(result, ClaimedJobAttempt)
    case.session.add.assert_called_once()
    attempt = case.session.add.call_args.args[0]
    assert isinstance(attempt, JobAttempt)
    assert attempt.id == result.job_attempt_id == case.args["job_attempt_id"]
    assert attempt.job_id == result.job_id == case.args["job_id"]
    assert attempt.attempt_no == result.attempt_no == 1
    assert attempt.purpose == "execution"
    assert attempt.status == "running"
    assert attempt.started_at == case.now
    assert attempt.ended_at is None
    assert attempt.worker_id == case.args["worker_id"]
    assert attempt.lease_token == result.lease_token == case.args["lease_token"]
    assert attempt.lease_expires_at == result.lease_expires_at == case.now + timedelta(seconds=60)
    assert attempt.error_json is None
    assert result.state_version == case.state.version == 6
    expected = before.model_dump(mode="json")
    index = 0 if first_job else 1
    expected["jobs"][index]["status"] = "running"
    assert result.state_data == StateData.model_validate(expected)
    assert result.state_data == StateData.model_validate(case.state.data)
    assert all(step.status == "idle" for step in result.state_data.jobs[index].steps)
    assert result.state_data.ticket == before.ticket
    assert result.state_data.outputs == before.outputs
    case.session.get.assert_called_once_with(Workflow, before.jobs[index].workflow_id, populate_existing=True)
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def test_claim_uses_ticket_state_attempt_run_lock_order(claim_case):
    case = claim_case
    case.repository.claim_job(**case.args)
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("scalar", "execute")]
    assert len(reads) == 6
    ticket, state, jobs, attempts, runs, clock = [sql(query) for _, query in reads]
    assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in ticket
    assert "FOR UPDATE" in ticket
    assert "NEATJOY.STATES" in state and "FOR UPDATE" in state
    assert "NEATJOY.JOBS" in jobs
    assert "NEATJOY.JOB_ATTEMPTS" in attempts and "FOR UPDATE OF JOB_ATTEMPTS" in attempts.replace("NEATJOY.", "")
    assert "ORDER BY NEATJOY.JOB_ATTEMPTS.ID" in attempts
    assert "NEATJOY.STEP_RUNS" in runs and "FOR UPDATE OF STEP_RUNS" in runs.replace("NEATJOY.", "")
    assert "CLOCK_TIMESTAMP()" in clock
    # Both conflict queries span all planned Jobs, not only the selected Job.
    all_ids = {case.previous_id, case.args["job_id"], case.future_id}
    for query in (reads[3][1], reads[4][1]):
        params = query.compile(dialect=postgresql.dialect()).params
        assert any(isinstance(value, list) and set(value) == all_ids for value in params.values())
    assert reads[1][1].get_execution_options()["populate_existing"] is True


def test_claim_requires_transaction(claim_case):
    claim_case.session.in_transaction.return_value = False
    reject(claim_case, RuntimeError, "active transaction")
    claim_case.session.scalar.assert_not_called()


@pytest.mark.parametrize("field", ["ticket_id", "job_id", "job_attempt_id", "lease_token"])
def test_claim_requires_uuid_inputs(claim_case, field):
    claim_case.args[field] = str(claim_case.args[field])
    reject(claim_case, TypeError, f"{field} must be a UUID")
    claim_case.session.scalar.assert_not_called()


@pytest.mark.parametrize("field", ["lease_duration_seconds", "expected_state_version"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "60", None])
def test_claim_rejects_invalid_integer(claim_case, field, value):
    claim_case.args[field] = value
    reject(claim_case, ValueError, field)
    claim_case.session.scalar.assert_not_called()


@pytest.mark.parametrize("worker", [None, "", "   ", "x" * 151])
def test_claim_requires_valid_worker_id(claim_case, worker):
    claim_case.args["worker_id"] = worker
    reject(claim_case, ValueError, "worker_id")
    claim_case.session.scalar.assert_not_called()


@pytest.mark.parametrize("has_block,error,message", [
    (None, LookupError, "Ticket not found"),
    (True, ValueError, "Ticket execution is blocked"),
])
def test_claim_rejects_before_reading_state(claim_case, has_block, error, message):
    claim_case.state.data = {"invalid": True}
    claim_case.session.scalar.side_effect = [has_block]
    reject(claim_case, error, message)
    claim_case.session.scalar.assert_called_once()
    claim_case.session.execute.assert_not_called()
    claim_case.session.get.assert_not_called()


def test_claim_requires_state(claim_case):
    claim_case.session.scalar.side_effect = [False, None]
    reject(claim_case, LookupError, "State not found")


def test_claim_rejects_stale_state(claim_case):
    claim_case.args["expected_state_version"] = 4
    reject(claim_case, ValueError, "State version mismatch")


def test_claim_rejects_invalid_state(claim_case):
    claim_case.state.data = {}
    reject(claim_case, ValidationError, "Field required")


def test_claim_rejects_wrong_ticket(claim_case):
    claim_case.state.data["ticket"]["id"] = str(uuid4())
    reject(claim_case, ValueError, "State Ticket mismatch")


@pytest.mark.parametrize("status", ["open", "closed"])
def test_claim_requires_in_progress_ticket(claim_case, status):
    claim_case.state.data["ticket"].update(status=status, closure_reason="cancelled" if status == "closed" else None)
    reject(claim_case, ValueError, "Ticket is not in_progress")


def test_claim_requires_job_in_state(claim_case):
    claim_case.args["job_id"] = uuid4()
    reject(claim_case, ValueError, "Job does not exist in State")


@pytest.mark.parametrize("status", ["idle", "running", "waiting", "failed"])
def test_claim_rejects_unfinished_previous_job(claim_case, status):
    claim_case.state.data["jobs"][0]["status"] = status
    reject(claim_case, ValueError, "Previous Jobs are not completed")


def test_claim_rejects_previous_decline(claim_case):
    claim_case.state.data["jobs"][0]["outcome"] = "declined"
    reject(claim_case, ValueError, "Previous Job has declined outcome")


@pytest.mark.parametrize("status", ["running", "waiting", "completed", "failed"])
def test_claim_does_not_resume_or_recover(claim_case, status):
    claim_case.state.data["jobs"][1]["status"] = status
    reject(claim_case, ValueError, "Job is not idle")


@pytest.mark.parametrize("status", ["running", "waiting", "completed", "failed", "skipped"])
def test_claim_requires_untouched_steps(claim_case, status):
    claim_case.state.data["jobs"][1]["steps"][0].update(
        status=status, step_run_id=None if status == "skipped" else str(uuid4()),
    )
    reject(claim_case, ValueError, "all Job Steps to be idle")


def test_claim_rejects_unresolved_previous_step(claim_case):
    claim_case.state.data["jobs"][0]["steps"][0]["status"] = "running"
    reject(claim_case, ValueError, "Previous Job has unresolved Step progress")


@pytest.mark.parametrize("kind", ["job", "step"])
def test_claim_rejects_started_future_job(claim_case, kind):
    future = claim_case.state.data["jobs"][2]
    if kind == "job":
        future["status"] = "running"
    else:
        future["steps"][0].update(status="completed", step_run_id=str(uuid4()))
    reject(claim_case, ValueError, "Later Jobs are not untouched and idle")


@pytest.mark.parametrize("problem", ["missing", "extra", "wrong_workflow"])
def test_claim_validates_persisted_job_plan(claim_case, problem):
    records = claim_case.plan.all.return_value
    if problem == "missing":
        records.pop(1)
    elif problem == "extra":
        records.append((uuid4(), uuid4()))
    else:
        records[1] = (records[1][0], uuid4())
    reject(claim_case, ValueError, "Persisted Jobs do not match State")
    claim_case.session.get.assert_not_called()


def test_claim_requires_pinned_workflow(claim_case):
    claim_case.session.get.return_value = None
    reject(claim_case, LookupError, "Workflow not found")


def test_claim_rejects_invalid_pinned_workflow(claim_case):
    claim_case.workflow_record.definition = {"schema_version": 999, "steps": []}
    reject(claim_case, ValidationError, "schema_version")


def test_claim_rejects_workflow_step_mismatch(claim_case):
    claim_case.state.data["jobs"][1]["steps"].reverse()
    reject(claim_case, ValueError, "Workflow and State steps do not match")


@pytest.mark.parametrize("job_scope", ["previous", "selected", "future"])
@pytest.mark.parametrize("status,ended", [("running", False), ("failed", False), ("running", True)],
                         ids=["running", "nonended", "inconsistent_running"])
def test_claim_rejects_unfinished_attempt_anywhere_on_ticket(claim_case, job_scope, status, ended):
    job_id = {"previous": claim_case.previous_id, "selected": claim_case.args["job_id"],
              "future": claim_case.future_id}[job_scope]
    claim_case.conflicts.all.return_value = [(uuid4(), job_id, status, claim_case.now if ended else None)]
    # No lease-expiry exception: any unfinished attempt is a conflict.
    reject(claim_case, ValueError, "unfinished JobAttempt")
    assert claim_case.session.scalar.call_count == 2


@pytest.mark.parametrize("job_scope", ["selected", "future"])
def test_claim_rejects_ended_attempt_history_on_idle_job(claim_case, job_scope):
    job_id = claim_case.args["job_id"] if job_scope == "selected" else claim_case.future_id
    claim_case.conflicts.all.return_value = [(uuid4(), job_id, "failed", claim_case.now)]
    reject(claim_case, ValueError, "existing attempt history")


def test_claim_rejects_unfinished_step_run(claim_case):
    claim_case.session.scalar.side_effect = [False, claim_case.state, uuid4()]
    reject(claim_case, ValueError, "unfinished StepRun")


def test_claim_flush_failure_propagates(claim_case):
    claim_case.session.flush.side_effect = RuntimeError("injected flush error")
    with pytest.raises(RuntimeError, match="injected flush error"):
        claim_case.repository.claim_job(**claim_case.args)
    # Mocked Session does not implement rollback. Caller must roll back the
    # actual transaction, including any staged State and Attempt changes.
    claim_case.session.commit.assert_not_called()
    claim_case.session.rollback.assert_not_called()
