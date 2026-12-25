"""Normal JobAttempt lifecycle unit tests: real contracts and SQL, mocked Session.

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
from backend_core.repositories.job_attempt import (
    ClaimedJobAttempt, FinalisedJobAttempt, JobAttemptRepository,
)
from backend_core.schemas.errors import ErrorData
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


# Normal execution lease renewal. These tests exercise the repository
# using real ORM objects and mocked Sessions; they do not simulate commits
# or concurrent PostgreSQL row changes. Those require integration tests.


@pytest.fixture
def renewal_case(claim_case):
    case = claim_case
    # Construct the persisted attempt independently of claim_job(). Keep
    # State in the fixture to detect accidental changes to logical progress.
    case.state.data["jobs"][1]["status"] = "running"
    case.attempt = JobAttempt(
        id=case.args["job_attempt_id"],
        job_id=case.args["job_id"],
        attempt_no=1,
        purpose="execution",
        status="running",
        started_at=case.now - timedelta(seconds=30),
        ended_at=None,
        worker_id=case.args["worker_id"],
        lease_token=case.args["lease_token"],
        lease_expires_at=case.now + timedelta(seconds=30),
        error_json=None,
    )
    case.args = {
        key: value for key, value in case.args.items()
        if key not in ("worker_id", "expected_state_version")
    }
    case.session.scalar.side_effect = [False, case.attempt, case.now]
    return case


def attempt_snapshot(attempt):
    return {column.key: deepcopy(getattr(attempt, column.key))
            for column in JobAttempt.__table__.columns}


def assert_renewal_no_other_operations(case):
    case.session.get.assert_not_called()
    case.session.execute.assert_not_called()
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.delete.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def reject_renewal(case, exception, message, read_count):
    before = attempt_snapshot(case.attempt)
    original_state = deepcopy(vars(case.state))
    with pytest.raises(exception, match=message):
        case.repository.renew_lease(**case.args)
    assert attempt_snapshot(case.attempt) == before
    assert vars(case.state) == original_state
    assert case.session.scalar.call_count == read_count
    case.session.flush.assert_not_called()
    assert_renewal_no_other_operations(case)


def test_renew_lease(renewal_case):
    case = renewal_case
    before = attempt_snapshot(case.attempt)
    original_state = deepcopy(vars(case.state))
    expires_at = case.repository.renew_lease(**case.args)
    # Extend from database time, not from the previous expiry.
    assert expires_at == case.now + timedelta(seconds=60)
    before["lease_expires_at"] = expires_at
    assert attempt_snapshot(case.attempt) == before
    assert vars(case.state) == original_state
    assert case.session.scalar.call_count == 3
    case.session.flush.assert_called_once_with()
    assert_renewal_no_other_operations(case)


@pytest.mark.parametrize("remaining", [1, 30, 60, 120],
                         ids=["nearly_expired", "extend", "same_expiry", "longer_lease"])
def test_renew_lease_never_shortens_or_accumulates(renewal_case, remaining):
    case = renewal_case
    case.attempt.lease_expires_at = case.now + timedelta(seconds=remaining)
    expected = case.now + timedelta(seconds=max(remaining, 60))
    assert case.repository.renew_lease(**case.args) == expected
    assert case.attempt.lease_expires_at == expected
    if remaining < 60:
        case.session.flush.assert_called_once_with()
    else:
        case.session.flush.assert_not_called()
    assert_renewal_no_other_operations(case)


def test_renewal_uses_scoped_ticket_attempt_locks_and_database_clock(renewal_case):
    case = renewal_case
    case.repository.renew_lease(**case.args)
    ticket_query, attempt_query, clock_query = [
        call.args[0] for call in case.session.scalar.call_args_list
    ]
    ticket_sql, attempt_sql, clock_sql = map(sql, (ticket_query, attempt_query, clock_query))
    assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in ticket_sql
    assert "WHERE NEATJOY.TICKETS.ID =" in ticket_sql
    assert "FOR UPDATE" in ticket_sql
    assert list(ticket_query.compile(dialect=postgresql.dialect()).params.values()) == [case.args["ticket_id"]]
    assert "JOIN NEATJOY.JOBS ON NEATJOY.JOBS.ID = NEATJOY.JOB_ATTEMPTS.JOB_ID" in attempt_sql
    assert "WHERE NEATJOY.JOB_ATTEMPTS.ID =" in attempt_sql
    assert "AND NEATJOY.JOB_ATTEMPTS.JOB_ID =" in attempt_sql
    assert "AND NEATJOY.JOBS.TICKET_ID =" in attempt_sql
    assert "FOR UPDATE OF JOB_ATTEMPTS" in attempt_sql.replace("NEATJOY.", "")
    assert attempt_query.get_execution_options()["populate_existing"] is True
    assert set(attempt_query.compile(dialect=postgresql.dialect()).params.values()) == {
        case.args["job_attempt_id"], case.args["job_id"], case.args["ticket_id"],
    }
    assert "CLOCK_TIMESTAMP()" in clock_sql
    assert "NEATJOY.STATES" not in " ".join((ticket_sql, attempt_sql, clock_sql))
    assert_renewal_no_other_operations(case)


def test_renewal_requires_transaction(renewal_case):
    renewal_case.session.in_transaction.return_value = False
    reject_renewal(renewal_case, RuntimeError, "active transaction", 0)


@pytest.mark.parametrize("field", ["ticket_id", "job_id", "job_attempt_id", "lease_token"])
@pytest.mark.parametrize("invalid", ["string", "none"])
def test_renewal_requires_uuid_inputs(renewal_case, field, invalid):
    case = renewal_case
    case.args[field] = str(case.args[field]) if invalid == "string" else None
    reject_renewal(case, TypeError, f"{field} must be a UUID", 0)


@pytest.mark.parametrize("value", [0, -1, True, False, 1.5, "60", None])
def test_renewal_rejects_invalid_duration(renewal_case, value):
    renewal_case.args["lease_duration_seconds"] = value
    reject_renewal(renewal_case, ValueError, "lease_duration_seconds", 0)


@pytest.mark.parametrize("has_block,exception,message", [
    (None, LookupError, "Ticket not found"),
    (True, ValueError, "Ticket execution is blocked"),
])
def test_renewal_rejects_at_ticket_guard(renewal_case, has_block, exception, message):
    case = renewal_case
    # The guard checks SQL NULL, not the block contents or State validity.
    case.state.data = {}
    case.session.scalar.side_effect = [has_block]
    reject_renewal(case, exception, message, 1)


@pytest.mark.parametrize("missing_scope", ["attempt", "job", "ticket"])
def test_renewal_rejects_missing_or_unrelated_attempt(renewal_case, missing_scope):
    case = renewal_case
    # A scoped database lookup returns no row for any mismatched identity.
    field = {"attempt": "job_attempt_id", "job": "job_id", "ticket": "ticket_id"}[missing_scope]
    case.args[field] = uuid4()
    case.session.scalar.side_effect = [False, None]
    reject_renewal(case, LookupError, "JobAttempt not found for Ticket and Job", 2)


@pytest.mark.parametrize("status,ended", [
    ("completed", True), ("yielded", True), ("failed", True),
    ("running", True), ("failed", False),
], ids=["completed", "yielded", "failed", "ended_running", "nonrunning_without_end"])
def test_renewal_requires_running_unended_attempt(renewal_case, status, ended):
    case = renewal_case
    case.attempt.status = status
    case.attempt.ended_at = case.now if ended else None
    reject_renewal(case, ValueError, "JobAttempt is not running", 2)


def test_renewal_rejects_wrong_token(renewal_case):
    renewal_case.args["lease_token"] = uuid4()
    reject_renewal(renewal_case, ValueError, "Invalid lease token", 2)


@pytest.mark.parametrize("purpose", ["reconciliation", None, "unexpected"])
def test_renewal_requires_execution_purpose(renewal_case, purpose):
    renewal_case.attempt.purpose = purpose
    reject_renewal(renewal_case, ValueError, "JobAttempt purpose is not execution", 2)


@pytest.mark.parametrize("remaining", [-1, 0, None], ids=["expired", "exact_expiry", "missing"])
def test_renewal_rejects_expired_or_missing_lease(renewal_case, remaining):
    case = renewal_case
    case.attempt.lease_expires_at = None if remaining is None else case.now + timedelta(seconds=remaining)
    reject_renewal(case, ValueError, "Execution lease has expired", 3)


def test_renewal_checks_clock_after_lock_wait(renewal_case):
    case = renewal_case
    expiry = case.attempt.lease_expires_at
    # Simulate the DB time advancing past expiry while locks are acquired.
    case.session.scalar.side_effect = [False, case.attempt, expiry + timedelta(microseconds=1)]
    reject_renewal(case, ValueError, "Execution lease has expired", 3)


def test_renewal_does_not_parse_or_modify_state(renewal_case):
    case = renewal_case
    # Lease metadata is independent of State. Quarantine, once established,
    # stops renewal; renewing alone never authorises execution on invalid State.
    case.state.data = {}
    original = deepcopy(vars(case.state))
    assert case.repository.renew_lease(**case.args) == case.now + timedelta(seconds=60)
    assert vars(case.state) == original
    assert_renewal_no_other_operations(case)


def test_renewal_flush_failure_propagates(renewal_case):
    case = renewal_case
    case.session.flush.side_effect = RuntimeError("injected renewal flush error")
    with pytest.raises(RuntimeError, match="injected renewal flush error"):
        case.repository.renew_lease(**case.args)
    case.session.flush.assert_called_once_with()
    # An actual Session transaction must roll back the staged expiry. A
    # mocked Session cannot implement rollback; do not return success.
    assert_renewal_no_other_operations(case)


# Normal Attempt finalisation. State and StepRun history are already persisted
# by StepRunRepository. These tests do not implement recovery or handler replay.


@pytest.fixture
def finalisation_case(renewal_case):
    case = renewal_case
    case.args.pop("lease_duration_seconds")
    case.args["expected_state_version"] = case.state.version
    case.run_ids = [uuid4(), uuid4()]
    case.run_rows = Mock()
    case.session.execute.side_effect = None
    case.session.execute.return_value = case.run_rows
    case.session.scalar.side_effect = [False, case.state, case.attempt, case.now]
    set_finalisation_progress(case, "completed")
    return case


def set_finalisation_progress(case, status, *, declined=False):
    job = case.state.data["jobs"][1]
    job.update(status=status, outcome="declined" if declined else None)
    job["steps"][0].update(status="completed", step_run_id=str(case.run_ids[0]),
                           outcome="unsupported_service" if declined else None)
    job["steps"][1].update(status="idle" if declined else status,
                           step_run_id=None if declined else str(case.run_ids[1]),
                           outcome=None)
    mapped = {"completed": "completed", "waiting": "yielded", "failed": "failed"}
    rows = [(case.run_ids[0], "validate_request", "completed",
             job["steps"][0]["outcome"], case.now - timedelta(seconds=2))]
    if not declined:
        rows.append((case.run_ids[1], "generate_quote", mapped[status], None,
                     case.now - timedelta(seconds=1)))
    case.run_rows.all.return_value = rows
    case.args["error"] = (ErrorData(code="handler_error", message=" Handler failed. ")
                          if status == "failed" else None)


def assert_finalisation_no_other_writes(case):
    case.session.get.assert_not_called()
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.delete.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def reject_finalisation(case, exception, message, read_count=None):
    original_attempt = attempt_snapshot(case.attempt)
    original_state = deepcopy(vars(case.state))
    original_rows = deepcopy(case.run_rows.all.return_value)
    with pytest.raises(exception, match=message):
        case.repository.finalise_attempt(**case.args)
    assert attempt_snapshot(case.attempt) == original_attempt
    assert vars(case.state) == original_state
    assert case.run_rows.all.return_value == original_rows
    if read_count is not None:
        assert case.session.scalar.call_count == read_count
    case.session.flush.assert_not_called()
    assert_finalisation_no_other_writes(case)


@pytest.mark.parametrize("status,expected,declined", [
    ("completed", "completed", False), ("completed", "completed", True),
    ("waiting", "yielded", False), ("failed", "failed", False),
], ids=["completed", "declined", "waiting", "failed"])
def test_finalise_attempt(finalisation_case, status, expected, declined):
    case = finalisation_case
    set_finalisation_progress(case, status, declined=declined)
    original = attempt_snapshot(case.attempt)
    original_state = deepcopy(vars(case.state))
    original_rows = deepcopy(case.run_rows.all.return_value)
    result = case.repository.finalise_attempt(**case.args)
    assert result == FinalisedJobAttempt(
        job_attempt_id=case.attempt.id, job_id=case.attempt.job_id,
        status=expected, ended_at=case.now,
    )
    original.update(status=expected, ended_at=case.now,
                    error_json={"code": "handler_error", "message": "Handler failed."}
                    if status == "failed" else None)
    assert attempt_snapshot(case.attempt) == original
    if status == "failed":
        case.args["error"].message = "Changed by caller."
        assert case.attempt.error_json == original["error_json"]
    assert vars(case.state) == original_state
    assert case.run_rows.all.return_value == original_rows
    case.session.flush.assert_called_once_with()
    assert_finalisation_no_other_writes(case)


@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_finalisation_allows_completed_prefix_from_prior_attempt(finalisation_case, status):
    case = finalisation_case
    set_finalisation_progress(case, status)
    case.attempt.attempt_no = 2
    # First Step's completed result belongs to the earlier, ended attempt.
    # Its full historical provenance is outside this normal-close operation.
    case.run_rows.all.return_value.pop(0)
    result = case.repository.finalise_attempt(**case.args)
    assert result.status == {"completed": "completed", "waiting": "yielded", "failed": "failed"}[status]


def test_finalisation_uses_scoped_locks_and_database_clock(finalisation_case):
    case = finalisation_case
    case.repository.finalise_attempt(**case.args)
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("scalar", "execute")]
    assert [name for name, _ in reads] == ["scalar", "scalar", "scalar", "execute", "scalar"]
    ticket, state, attempt, runs, clock = [sql(query) for _, query in reads]
    assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in ticket and "FOR UPDATE" in ticket
    assert "NEATJOY.STATES" in state and "FOR UPDATE" in state
    assert reads[1][1].get_execution_options()["populate_existing"] is True
    assert "JOIN NEATJOY.JOBS ON NEATJOY.JOBS.ID = NEATJOY.JOB_ATTEMPTS.JOB_ID" in attempt
    assert "NEATJOY.JOBS.TICKET_ID =" in attempt and "NEATJOY.JOBS.WORKFLOW_ID =" in attempt
    assert "FOR UPDATE OF JOB_ATTEMPTS" in attempt.replace("NEATJOY.", "")
    assert reads[2][1].get_execution_options()["populate_existing"] is True
    assert set(reads[2][1].compile(dialect=postgresql.dialect()).params.values()) == {
        case.args["ticket_id"], case.args["job_id"], case.args["job_attempt_id"],
        StateData.model_validate(case.state.data).jobs[1].workflow_id,
    }
    assert "NEATJOY.STEP_RUNS.JOB_ATTEMPT_ID =" in runs
    assert "ORDER BY NEATJOY.STEP_RUNS.ID" in runs
    assert "FOR UPDATE OF STEP_RUNS" in runs.replace("NEATJOY.", "")
    assert list(reads[3][1].compile(dialect=postgresql.dialect()).params.values()) == [case.args["job_attempt_id"]]
    assert "CLOCK_TIMESTAMP()" in clock


def test_finalisation_requires_transaction(finalisation_case):
    finalisation_case.session.in_transaction.return_value = False
    reject_finalisation(finalisation_case, RuntimeError, "active transaction", 0)


@pytest.mark.parametrize("field", ["ticket_id", "job_id", "job_attempt_id", "lease_token"])
def test_finalisation_requires_uuid_inputs(finalisation_case, field):
    finalisation_case.args[field] = str(finalisation_case.args[field])
    reject_finalisation(finalisation_case, TypeError, f"{field} must be a UUID", 0)


@pytest.mark.parametrize("version", [0, -1, True, 1.5, "5", None])
def test_finalisation_requires_valid_version(finalisation_case, version):
    finalisation_case.args["expected_state_version"] = version
    reject_finalisation(finalisation_case, ValueError, "expected_state_version", 0)


@pytest.mark.parametrize("has_block,exception,message", [
    (None, LookupError, "Ticket not found"),
    (True, ValueError, "Ticket execution is blocked"),
])
def test_finalisation_rejects_before_reading_state(finalisation_case, has_block, exception, message):
    case = finalisation_case
    case.state.data = {}
    case.session.scalar.side_effect = [has_block]
    reject_finalisation(case, exception, message, 1)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,exception,message", [
    ("missing", LookupError, "State not found"),
    ("stale", ValueError, "State version mismatch"),
    ("invalid", ValidationError, "Field required"),
    ("wrong_ticket", ValueError, "State Ticket mismatch"),
    ("open", ValueError, "Ticket is not in_progress"),
    ("closed", ValueError, "Ticket is not in_progress"),
    ("missing_job", ValueError, "Job does not exist in State"),
    ("previous_waiting", ValueError, "Previous Jobs are not completed"),
    ("previous_declined", ValueError, "Previous Job has declined outcome"),
    ("idle", ValueError, "normal finalisation point"),
    ("running", ValueError, "normal finalisation point"),
])
def test_finalisation_rejects_invalid_logical_state(finalisation_case, problem, exception, message):
    case = finalisation_case
    if problem == "missing":
        case.session.scalar.side_effect = [False, None]
    elif problem == "stale":
        case.args["expected_state_version"] -= 1
    elif problem == "invalid":
        case.state.data = {}
    elif problem == "wrong_ticket":
        case.state.data["ticket"]["id"] = str(uuid4())
    elif problem in ("open", "closed"):
        case.state.data["ticket"].update(status=problem,
            closure_reason="cancelled" if problem == "closed" else None)
    elif problem == "missing_job":
        case.args["job_id"] = uuid4()
    elif problem == "previous_waiting":
        case.state.data["jobs"][0]["status"] = "waiting"
    elif problem == "previous_declined":
        case.state.data["jobs"][0]["outcome"] = "declined"
    else:
        case.state.data["jobs"][1]["status"] = problem
    reject_finalisation(case, exception, message, 2)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("status,problem,message", [
    ("completed", "running", "running Step"),
    ("completed", "idle", "inconsistent Step progress"),
    ("waiting", "no_stop", "stopping point does not match"),
    ("waiting", "two_stops", "stopping point does not match"),
    ("failed", "wrong_stop", "stopping point does not match"),
])
def test_finalisation_checks_logical_stopping_point(finalisation_case, status, problem, message):
    case = finalisation_case
    set_finalisation_progress(case, status)
    steps = case.state.data["jobs"][1]["steps"]
    if problem == "idle":
        steps[1].update(status="idle", step_run_id=None)
    elif problem == "running":
        steps[1]["status"] = "running"
    elif problem == "no_stop":
        steps[1]["status"] = "completed"
    elif problem == "two_stops":
        steps[0]["status"] = "waiting"
    else:
        steps[1]["status"] = "waiting"
    reject_finalisation(case, ValueError, message, 2)


@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_finalisation_requires_correct_error_presence(finalisation_case, status):
    case = finalisation_case
    set_finalisation_progress(case, status)
    case.args["error"] = None if status == "failed" else ErrorData(code="handler_error", message="Failure.")
    reject_finalisation(case, ValueError,
        "Failed attempts require ErrorData" if status == "failed" else "ErrorData is only allowed", 2)


@pytest.mark.parametrize("problem,exception,message", [
    ("raw", TypeError, "error must be ErrorData"),
    ("code", ValidationError, "code"),
    ("message", ValidationError, "message"),
])
def test_finalisation_revalidates_error(finalisation_case, problem, exception, message):
    case = finalisation_case
    set_finalisation_progress(case, "failed")
    case.args["error"] = ({"code": "handler_error", "message": "Failure."} if problem == "raw"
                          else case.args["error"].model_copy(update={problem: "INVALID" if problem == "code" else " "}))
    reject_finalisation(case, exception, message, 0)


@pytest.mark.parametrize("problem,exception,message", [
    ("missing_scope", LookupError, "JobAttempt not found for Ticket, Job and Workflow"),
    ("completed", ValueError, "JobAttempt is not running"),
    ("yielded", ValueError, "JobAttempt is not running"),
    ("failed", ValueError, "JobAttempt is not running"),
    ("ended_running", ValueError, "JobAttempt is not running"),
    ("token", ValueError, "Invalid lease token"),
    ("reconciliation", ValueError, "JobAttempt purpose is not execution"),
    ("null_purpose", ValueError, "JobAttempt purpose is not execution"),
])
def test_finalisation_checks_attempt_ownership(finalisation_case, problem, exception, message):
    case = finalisation_case
    if problem == "missing_scope":
        case.session.scalar.side_effect = [False, case.state, None]
    elif problem in ("completed", "yielded", "failed"):
        case.attempt.status, case.attempt.ended_at = problem, case.now
    elif problem == "ended_running":
        case.attempt.ended_at = case.now
    elif problem == "token":
        case.args["lease_token"] = uuid4()
    else:
        case.attempt.purpose = None if problem == "null_purpose" else problem
    reject_finalisation(case, exception, message, 3)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("running", "unfinished StepRun"),
    ("missing_end", "unfinished StepRun"),
    ("empty", "no StepRun history"),
    ("wrong_id", "history does not match State"),
    ("wrong_key", "history does not match State"),
    ("wrong_status", "history does not match State"),
    ("wrong_outcome", "history does not match State"),
    ("extra_run", "history does not match State"),
    ("stale_stop", "stopping result is not from this JobAttempt"),
    ("duplicate_reference", "Duplicate StepRun reference"),
])
def test_finalisation_rejects_inconsistent_current_attempt_history(finalisation_case, problem, message):
    case = finalisation_case
    rows = case.run_rows.all.return_value
    if problem == "empty":
        rows.clear()
    elif problem == "stale_stop":
        rows.pop()
    elif problem == "extra_run":
        rows.append((uuid4(), "validate_request", "completed", None, case.now))
    elif problem == "duplicate_reference":
        case.state.data["jobs"][1]["steps"][1]["step_run_id"] = str(case.run_ids[0])
    else:
        row = list(rows[-1])
        index, value = {
            "running": (2, "running"), "missing_end": (4, None),
            "wrong_id": (0, uuid4()), "wrong_key": (1, "wrong_step"),
            "wrong_status": (2, "failed"), "wrong_outcome": (3, "different"),
        }[problem]
        row[index] = value
        rows[-1] = tuple(row)
    reject_finalisation(case, ValueError, message, 3)
    case.session.execute.assert_called_once()


@pytest.mark.parametrize("remaining", [-1, 0, None], ids=["expired", "exact_expiry", "missing"])
def test_finalisation_rejects_expired_lease(finalisation_case, remaining):
    case = finalisation_case
    case.attempt.lease_expires_at = None if remaining is None else case.now + timedelta(seconds=remaining)
    reject_finalisation(case, ValueError, "Execution lease has expired", 4)


@pytest.mark.parametrize("problem", ["future_attempt", "future_run"])
def test_finalisation_rejects_end_before_execution(finalisation_case, problem):
    case = finalisation_case
    if problem == "future_attempt":
        case.attempt.started_at = case.now + timedelta(seconds=1)
    else:
        rows = case.run_rows.all.return_value
        rows[-1] = (*rows[-1][:4], case.now + timedelta(seconds=1))
    reject_finalisation(case, ValueError, "end time precedes execution history", 4)


def test_finalisation_flush_failure_propagates(finalisation_case):
    case = finalisation_case
    original_state = deepcopy(vars(case.state))
    case.session.flush.side_effect = RuntimeError("injected finalisation flush error")
    with pytest.raises(RuntimeError, match="injected finalisation flush error"):
        case.repository.finalise_attempt(**case.args)
    assert vars(case.state) == original_state
    case.session.flush.assert_called_once_with()
    # Caller rolls back staged Attempt changes; mock does not simulate rollback.
    assert_finalisation_no_other_writes(case)



@pytest.mark.parametrize("status,suffix_status", [
    ("completed", "skipped"), ("waiting", "idle"), ("failed", "idle"),
], ids=["early_completion", "first_step_waiting", "first_step_failed"])
def test_finalisation_after_first_step(finalisation_case, status, suffix_status):
    case = finalisation_case
    set_finalisation_progress(case, status)
    steps = case.state.data["jobs"][1]["steps"]
    steps[0].update(status=status, outcome=None)
    steps[1].update(status=suffix_status, step_run_id=None, outcome=None)
    expected = {"completed": "completed", "waiting": "yielded", "failed": "failed"}[status]
    case.run_rows.all.return_value = [(
        case.run_ids[0], "validate_request", expected, None, case.now - timedelta(seconds=1),
    )]
    assert case.repository.finalise_attempt(**case.args).status == expected
    case.session.flush.assert_called_once_with()


def test_finalisation_first_attempt_requires_its_full_selected_history(finalisation_case):
    case = finalisation_case
    # The terminal Step exists, but the selected earlier Step does not
    # belong to this first Attempt. There can be no legitimate prior prefix.
    case.run_rows.all.return_value.pop(0)
    reject_finalisation(case, ValueError, "First JobAttempt history does not cover State", 3)


# The recovery service owns the full locked validation; this repository
# staging operation only inserts the already validated ownership generation.


@pytest.fixture
def reclaimed_attempt_case(renewal_case):
    case = renewal_case
    source = case.attempt
    source.status = "failed"
    source.ended_at = case.now - timedelta(seconds=1)
    source.lease_expires_at = source.ended_at
    source.error_json = {"code": "lease_expired", "message": "Expired."}
    source.attempt_no = 3
    case.session.scalar.side_effect = [case.now]
    case.args = dict(
        source=source, progress=StateData.model_validate(case.state.data),
        state_version=case.state.version, job_attempt_id=uuid4(), lease_token=uuid4(),
        worker_id="reclaim-worker", duration=timedelta(seconds=60), not_before=case.now,
    )
    return case


def test_stage_reclaimed_attempt_uses_shared_claim_contract(reclaimed_attempt_case):
    case = reclaimed_attempt_case
    original = attempt_snapshot(case.attempt)
    progress = deepcopy(case.args["progress"].model_dump(mode="json"))
    result = case.repository.stage_reclaimed_attempt(**case.args)
    new = case.session.add.call_args.args[0]
    assert isinstance(result, ClaimedJobAttempt)
    assert isinstance(new, JobAttempt)
    assert new.id == result.job_attempt_id == case.args["job_attempt_id"]
    assert new.job_id == result.job_id == case.attempt.job_id
    assert new.attempt_no == result.attempt_no == 4
    assert new.purpose == "execution" and new.status == "running"
    assert new.started_at == case.now and new.ended_at is None
    assert new.lease_token == result.lease_token == case.args["lease_token"]
    assert new.lease_expires_at == result.lease_expires_at == case.now + timedelta(seconds=60)
    assert result.state_version == case.state.version
    assert result.state_data.model_dump(mode="json") == progress
    assert attempt_snapshot(case.attempt) == original
    assert "CLOCK_TIMESTAMP()" in sql(case.session.scalar.call_args.args[0])
    case.session.scalar.assert_called_once()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("source_running", "Invalid source JobAttempt"),
    ("source_purpose", "Invalid source JobAttempt"),
    ("unended_source", "Invalid source JobAttempt"),
    ("source_active_lease", "Invalid source JobAttempt"),
    ("source_number_overflow", "Invalid source JobAttempt"),
    ("old_id", "fresh attempt ID and lease token"),
    ("old_token", "fresh attempt ID and lease token"),
    ("nonpositive_duration", "positive lease duration"),
    ("running_step", "at a Step boundary"),
    ("job_idle", "at a Step boundary"),
    ("ticket_closed", "at a Step boundary"),
    ("not_due", "not due"),
])
def test_stage_reclaimed_attempt_rejects_invalid_local_write_conditions(reclaimed_attempt_case, problem, message):
    case = reclaimed_attempt_case
    source = case.attempt
    if problem == "source_running":
        source.status = "running"
    elif problem == "source_purpose":
        source.purpose = "reconciliation"
    elif problem == "unended_source":
        source.ended_at = None
    elif problem == "source_active_lease":
        source.lease_expires_at = case.now
    elif problem == "source_number_overflow":
        source.attempt_no = 2_147_483_647
    elif problem == "old_id":
        case.args["job_attempt_id"] = source.id
    elif problem == "old_token":
        case.args["lease_token"] = source.lease_token
    elif problem == "nonpositive_duration":
        case.args["duration"] = timedelta(0)
    elif problem in ("running_step", "job_idle", "ticket_closed"):
        data = case.args["progress"].model_dump(mode="json")
        if problem == "running_step":
            data["jobs"][1]["steps"][0].update(status="running", step_run_id=str(uuid4()))
        elif problem == "job_idle":
            data["jobs"][1]["status"] = "idle"
        else:
            data["ticket"].update(status="closed", closure_reason="cancelled")
        case.args["progress"] = StateData.model_validate(data)
    else:
        case.args["not_before"] = case.now + timedelta(seconds=1)
    before = attempt_snapshot(source)
    with pytest.raises(ValueError, match=message):
        case.repository.stage_reclaimed_attempt(**case.args)
    assert attempt_snapshot(source) == before
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def test_stage_reclaimed_attempt_requires_transaction(reclaimed_attempt_case):
    case = reclaimed_attempt_case
    case.session.in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="active transaction"):
        case.repository.stage_reclaimed_attempt(**case.args)
    case.session.scalar.assert_not_called()
    case.session.add.assert_not_called()


# A Step retry has an already-selected interrupted Step, unlike Job reclaim.


@pytest.fixture
def retry_attempt_case(reclaimed_attempt_case):
    case = reclaimed_attempt_case
    data = case.args["progress"].model_dump(mode="json")
    run_id = uuid4()
    data["jobs"][1]["steps"][0].update(status="running", step_run_id=str(run_id))
    case.args["progress"] = StateData.model_validate(data)
    case.args["source_step_run_id"] = run_id
    return case


@pytest.mark.parametrize("purpose", ["execution", "reconciliation"])
def test_stage_interrupted_attempt_reuses_claim(retry_attempt_case, purpose):
    case = retry_attempt_case
    old = attempt_snapshot(case.attempt)
    before = case.args["progress"].model_copy(deep=True)
    stage = (case.repository.stage_retry_attempt if purpose == "execution"
             else case.repository.stage_reconciliation_attempt)
    claim = stage(**case.args)
    created = case.session.add.call_args.args[0]
    assert isinstance(created, JobAttempt)
    assert claim.job_attempt_id == created.id == case.args["job_attempt_id"]
    assert claim.job_id == created.job_id == case.attempt.job_id
    assert claim.attempt_no == created.attempt_no == case.attempt.attempt_no + 1
    assert created.purpose == claim.purpose == purpose and created.status == "running"
    assert created.lease_token == claim.lease_token == case.args["lease_token"]
    assert created.started_at == case.now
    assert claim.lease_expires_at == created.lease_expires_at == case.now + timedelta(seconds=60)
    assert created.error_json is created.ended_at is None
    assert claim.state_data == before  # not a permission to execute
    assert claim.state_version == case.state.version
    assert attempt_snapshot(case.attempt) == old
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


@pytest.mark.parametrize("purpose", ["execution", "reconciliation"])
@pytest.mark.parametrize("problem,error,message", [
    ("no_transaction", RuntimeError, "active transaction"),
    ("wrong_source_type", TypeError, "source_step_run_id must be a UUID"),
    ("wrong_source_id", ValueError, "selected interrupted Step"),
    ("idle_step", ValueError, "selected interrupted Step"),
    ("two_running_steps", ValueError, "selected interrupted Step"),
    ("wrong_job_status", ValueError, "selected interrupted Step"),
    ("source_running", ValueError, "Invalid source JobAttempt"),
    ("source_reconcile", ValueError, "Invalid source JobAttempt"),
    ("same_id", ValueError, "fresh attempt ID and lease token"),
    ("same_token", ValueError, "fresh attempt ID and lease token"),
    ("not_due", ValueError, "not due"),
])
def test_stage_interrupted_attempt_local_write_guards(retry_attempt_case, problem, error, message, purpose):
    case = retry_attempt_case
    if problem == "no_transaction":
        case.session.in_transaction.return_value = False
    elif problem == "wrong_source_type":
        case.args["source_step_run_id"] = None
    elif problem == "wrong_source_id":
        case.args["source_step_run_id"] = uuid4()
    elif problem in ("idle_step", "two_running_steps", "wrong_job_status"):
        data = case.args["progress"].model_dump(mode="json")
        job = data["jobs"][1]
        if problem == "idle_step":
            job["steps"][0].update(status="idle", step_run_id=None)
        elif problem == "two_running_steps":
            job["steps"][1].update(status="running", step_run_id=str(uuid4()))
        else:
            job["status"] = "waiting"
        case.args["progress"] = StateData.model_validate(data)
    elif problem == "source_running":
        case.attempt.status = "running"
    elif problem == "source_reconcile":
        case.attempt.purpose = "reconciliation"
    elif problem == "same_id":
        case.args["job_attempt_id"] = case.attempt.id
    elif problem == "same_token":
        case.args["lease_token"] = case.attempt.lease_token
    else:
        case.args["not_before"] = case.now + timedelta(seconds=1)
    old = attempt_snapshot(case.attempt)
    with pytest.raises(error, match=message):
        stage = (case.repository.stage_retry_attempt if purpose == "execution"
                 else case.repository.stage_reconciliation_attempt)
        stage(**case.args)
    assert attempt_snapshot(case.attempt) == old
    for method in ("add", "flush", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()


# Stage 9A: local repository write guards after service-validated probe ownership.


@pytest.fixture
def probe_lease_case(renewal_case):
    case = renewal_case
    case.attempt.purpose = "reconciliation"
    case.session.scalar.side_effect = [case.now]
    case.probe_args = dict(attempt=case.attempt, lease_token=case.attempt.lease_token,
                           inspected_at=case.now, duration=timedelta(seconds=60))
    return case


@pytest.mark.parametrize("remaining", [1, 60, 120])
def test_stage_reconciliation_lease_renewal(probe_lease_case, remaining):
    case = probe_lease_case
    case.attempt.lease_expires_at = case.now + timedelta(seconds=remaining)
    original = attempt_snapshot(case.attempt)
    state = deepcopy(vars(case.state))
    expiry = case.now + timedelta(seconds=max(60, remaining))
    assert case.repository.stage_reconciliation_lease_renewal(**case.probe_args) == expiry
    original["lease_expires_at"] = expiry
    assert attempt_snapshot(case.attempt) == original
    assert vars(case.state) == state
    assert case.session.flush.call_count == int(remaining < 60)
    assert "CLOCK_TIMESTAMP()" in sql(case.session.scalar.call_args.args[0])
    case.session.scalar.assert_called_once()
    assert_renewal_no_other_operations(case)


@pytest.mark.parametrize("problem,error,message", [
    ("no_transaction", RuntimeError, "active transaction"),
    ("bad_token", TypeError, "lease_token must be a UUID"),
    ("wrong_token", ValueError, "Invalid lease token"),
    ("zero_duration", ValueError, "positive lease duration"),
    ("bad_duration", ValueError, "positive lease duration"),
    ("normal_purpose", ValueError, "purpose is not reconciliation"),
    ("ended", ValueError, "JobAttempt is not running"),
    ("not_running", ValueError, "JobAttempt is not running"),
    ("error", ValueError, "error diagnostics"),
    ("expired", ValueError, "lease has expired"),
    ("exact_expiry", ValueError, "lease has expired"),
    ("missing_expiry", ValueError, "lease has expired"),
    ("regressed_clock", ValueError, "clock precedes"),
    ("future_start", ValueError, "clock precedes"),
])
def test_stage_reconciliation_renewal_local_guards(probe_lease_case, problem, error, message):
    case = probe_lease_case
    if problem == "no_transaction":
        case.session.in_transaction.return_value = False
    elif problem == "bad_token":
        case.probe_args["lease_token"] = str(case.attempt.lease_token)
    elif problem == "wrong_token":
        case.probe_args["lease_token"] = uuid4()
    elif problem == "zero_duration":
        case.probe_args["duration"] = timedelta(0)
    elif problem == "bad_duration":
        case.probe_args["duration"] = 60
    elif problem == "normal_purpose":
        case.attempt.purpose = "execution"
    elif problem == "ended":
        case.attempt.ended_at = case.now
    elif problem == "not_running":
        case.attempt.status = "failed"
    elif problem == "error":
        case.attempt.error_json = {"code": "handler_error", "message": "Unexpected."}
    elif problem in ("expired", "exact_expiry", "missing_expiry"):
        case.attempt.lease_expires_at = None if problem == "missing_expiry" else case.now - timedelta(seconds=int(problem == "expired"))
    elif problem == "regressed_clock":
        case.session.scalar.side_effect = [case.now - timedelta(microseconds=1)]
    else:
        case.attempt.started_at = case.now + timedelta(seconds=1)
    before = attempt_snapshot(case.attempt)
    with pytest.raises(error, match=message):
        case.repository.stage_reconciliation_lease_renewal(**case.probe_args)
    assert attempt_snapshot(case.attempt) == before
    case.session.flush.assert_not_called()
    assert_renewal_no_other_operations(case)
