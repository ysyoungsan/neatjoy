"""Recovery assessment and finalisation tests: real contracts, mocked Session.

No external handlers, CrewAI kickoff or actual database effects.
The routing callback is the same contract used by JobFlowManager; tests
supply explicit routing decisions to isolate assessment from CrewAI.
"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.recovery_action import RecoveryAction
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.job_attempt import ClaimedJobAttempt, FinalisedJobAttempt
from backend_core.repositories.recovery import RecoveryRepository
from config import RecoveryBudgetConfig
from handlers.registry import HandlerRegistry
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.reconciliation import ReconciliationEvidence, ReconciliationResult
from backend_core.schemas.recovery import RecoveryConfig
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult, WorkflowDefinition
from executors.step_executor import StepExecutor
from schemas import RecoveryAssessment, RecoveryBudgetAssessment
from services.job_recovery import JobRecoveryService
from services.lease_renewal import LeaseRenewalError, LeaseRenewalService


@pytest.fixture
def case():
    ticket_id, job_id, workflow_id = (uuid4() for _ in range(3))
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 3,
        "steps": [
            {"key": "validate_request", "type": "function", "handler": "validate_request",
             "transitions": {"valid": "generate_quote", "unsupported_service": "$declined"},
             "recovery": {"policy": "retry", "max_retries": 2, "retry_delay_seconds": 15}},
            {"key": "generate_quote", "type": "function", "handler": "generate_quote",
             "recovery": {"policy": "reconcile"}},
        ],
    })
    state = SimpleNamespace(version=5, data={
        "ticket": {"id": str(ticket_id), "type": "booking", "status": "in_progress"},
        "jobs": [{"id": str(job_id), "workflow_id": str(workflow_id), "status": "idle",
                  "steps": [{"key": step.key, "status": "idle"} for step in workflow.steps]}],
        "outputs": {},
    })
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    ticket = SimpleNamespace(execution_block=None)
    block_read, plan, definitions, attempt_read, run_read = (Mock() for _ in range(5))
    block_read.one_or_none.return_value = (ticket, False)
    plan.all.return_value = [(job_id, workflow_id)]
    definitions.all.return_value = [(workflow_id, workflow.model_dump(mode="json"))]
    attempts, runs = [], []
    attempt_read.all.return_value = attempts
    run_read.all.return_value = runs
    session = MagicMock(spec=Session)
    session.in_transaction.return_value = True
    session.execute.side_effect = [block_read, plan, definitions]
    session.scalar.side_effect = [state, now, 3]  # exhausted Job reclaim budget for legacy finalisation cases
    session.scalars.side_effect = [attempt_read, run_read]
    route = Mock(return_value=SimpleNamespace(status="ready", step=workflow.steps[0], job_outcome=None))
    return SimpleNamespace(
        service=JobRecoveryService(session, route), session=session, route=route,
        ticket_id=ticket_id, job_id=job_id, workflow_id=workflow_id, workflow=workflow,
        state=state, ticket=ticket, block_read=block_read, plan=plan,
        definitions=definitions, attempts=attempts, runs=runs, now=now,
    )


def job(case):
    return case.state.data["jobs"][0]


def route(case, status, index=None, outcome=None):
    case.route.return_value = SimpleNamespace(
        status=status, step=None if index is None else case.workflow.steps[index],
        job_outcome=outcome,
    )


def add_attempt(case, *, remaining=-1, status="running", purpose="execution", job_id=None,
                attempt_no=1):
    attempt = JobAttempt(
        id=uuid4(), job_id=job_id or case.job_id, attempt_no=attempt_no,
        status=status, purpose=purpose, worker_id="pytest-worker", lease_token=uuid4(),
        started_at=case.now - timedelta(minutes=5),
        ended_at=None if status == "running" else case.now - timedelta(seconds=2),
        lease_expires_at=None if remaining is None else case.now + timedelta(seconds=remaining),
        error_json=None,
    )
    case.attempts.append(attempt)
    return attempt


def add_run(case, attempt, index=0, status="running", outcome=None, *, select_run=True):
    key = case.workflow.steps[index].key
    run = StepRun(
        id=uuid4(), job_attempt_id=attempt.id, step_key=key,
        status=status, outcome=outcome, operation_key=f"{attempt.job_id}:{key}",
        started_at=case.now - timedelta(seconds=40),
        ended_at=None if status == "running" else case.now - timedelta(seconds=3),
        error_json=None,
    )
    case.runs.append(run)
    if select_run:
        job(case)["steps"][index].update(
            status="waiting" if status == "yielded" else status,
            step_run_id=str(run.id), outcome=outcome,
        )
    return run


def prepare_running(case, remaining=-1, phase="before_step"):
    job(case)["status"] = "running"
    attempt = add_attempt(case, remaining=remaining)
    if phase == "before_step":
        route(case, "ready", 0)
    elif phase == "between_steps":
        add_run(case, attempt, status="completed", outcome="valid")
        route(case, "ready", 1)
    elif phase == "during_step":
        add_run(case, attempt)
        route(case, "recovery_required", 0)
    elif phase == "during_second_step":
        add_run(case, attempt, status="completed", outcome="valid")
        add_run(case, attempt, index=1)
        route(case, "recovery_required", 1)
    else:
        raise AssertionError(phase)
    return attempt


def prepare_stopping(case, status, *, remaining=-1, attempt_ended=False):
    job(case)["status"] = "completed" if status == "declined" else status
    attempt_status = {"completed": "completed", "declined": "completed",
                      "waiting": "yielded", "failed": "failed"}[status]
    attempt = add_attempt(case, remaining=remaining, status=attempt_status if attempt_ended else "running")
    if status == "completed":
        add_run(case, attempt, status="completed", outcome="valid")
        run = add_run(case, attempt, index=1, status="completed")
        route(case, "completed")
    elif status == "declined":
        run = add_run(case, attempt, status="completed", outcome="unsupported_service")
        job(case)["outcome"] = "declined"
        route(case, "completed", outcome="declined")
    else:
        run = add_run(case, attempt, status=attempt_status)
        route(case, status, 0)
    return attempt, run


def snapshot(records):
    return [{column.key: deepcopy(getattr(record, column.key)) for column in record.__table__.columns}
            for record in records]


def assert_no_writes(case):
    for method in ("add", "add_all", "delete", "flush", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()


def assess(case, disposition):
    before = deepcopy(vars(case.state))
    block_before = deepcopy(case.ticket.execution_block)
    attempts_before, runs_before = snapshot(case.attempts), snapshot(case.runs)
    result = case.service.assess(case.ticket_id)
    assert isinstance(result, RecoveryAssessment)
    assert result.disposition == disposition
    assert result.ticket_id == case.ticket_id
    assert vars(case.state) == before
    assert case.ticket.execution_block == block_before
    assert snapshot(case.attempts) == attempts_before
    assert snapshot(case.runs) == runs_before
    assert_no_writes(case)
    return result


def quarantine(case, code="inconsistent_execution", message=None):
    result = assess(case, "quarantine_required")
    assert result.error.code == code
    if message is not None:
        assert message in result.error.message
    # A finding does not persist a quarantine, grant a lease or authorise replay.
    assert result.recovery_config is None
    return result


def sql(query):
    return str(query.compile(dialect=postgresql.dialect())).upper()


def test_requires_transaction(case):
    case.session.in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="active transaction"):
        case.service.assess(case.ticket_id)
    case.session.execute.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("value", [None, "not-a-uuid", 1])
def test_requires_ticket_uuid(case, value):
    with pytest.raises(TypeError, match="ticket_id must be a UUID"):
        case.service.assess(value)
    case.session.execute.assert_not_called()


def test_missing_ticket_is_not_quarantine(case):
    case.block_read.one_or_none.return_value = None
    with pytest.raises(LookupError, match="Ticket not found"):
        case.service.assess(case.ticket_id)
    case.session.scalar.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("policy", ["manual", "reconcile", "retry"])
def test_existing_block_precedes_state_and_history(case, policy):
    fields = {} if policy == "manual" else dict(job_id=case.job_id,
                step_key="validate_request", source_step_run_id=uuid4())
    block = ExecutionBlock(id=uuid4(), policy=policy, created_at=case.now,
                           error=ErrorData(code="external_result_unknown", message="Fixture block."),
                           **fields)
    case.ticket.execution_block = block.model_dump(mode="json")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    case.state.data = {}
    result = assess(case, "execution_blocked")
    assert result.block == block
    assert result.state_version is None
    assert result.source_step_run_id == block.source_step_run_id
    case.session.execute.assert_called_once()
    case.session.scalar.assert_not_called()
    case.session.scalars.assert_not_called()
    case.route.assert_not_called()


@pytest.mark.parametrize("malformed", [{}, {"policy": "manual"}, None, []])
def test_malformed_nonnull_block_is_quarantined(case, malformed):
    case.ticket.execution_block = malformed
    # SQL non-null predicate remains authoritative even if JSON decodes to None.
    case.block_read.one_or_none.return_value = (case.ticket, True)
    quarantine(case, "invalid_execution_block")
    case.session.scalar.assert_not_called()
    case.session.execute.assert_called_once()


def test_ticket_not_initialised(case):
    case.session.scalar.side_effect = [None]
    case.plan.all.return_value = []
    assert assess(case, "not_initialised").state_version is None
    case.session.scalars.assert_not_called()
    case.route.assert_not_called()


def test_missing_state_with_persisted_jobs(case):
    case.session.scalar.side_effect = [None]
    quarantine(case, "missing_state")
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("invalid", ["schema", "ticket_id", "version", "missing_job", "extra_job", "wrong_workflow"])
def test_invalid_state_or_job_plan(case, invalid):
    if invalid == "schema":
        case.state.data = {"secret": "must not leak"}
    elif invalid == "ticket_id":
        case.state.data["ticket"]["id"] = str(uuid4())
    elif invalid == "version":
        case.state.version = 0
    elif invalid == "missing_job":
        case.plan.all.return_value.clear()
    elif invalid == "extra_job":
        case.plan.all.return_value.append((uuid4(), case.workflow_id))
    else:
        case.plan.all.return_value[0] = (case.job_id, uuid4())
    code = "invalid_state" if invalid in ("schema", "ticket_id", "version") else "inconsistent_job_plan"
    result = quarantine(case, code)
    assert "must not leak" not in result.error.message
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("invalid", ["missing", "version", "step_order", "outcome", "decision"])
def test_invalid_workflow_or_routing(case, invalid):
    if invalid == "missing":
        case.definitions.all.return_value = []
    elif invalid == "version":
        case.definitions.all.return_value = [(case.workflow_id, {"schema_version": 999, "steps": []})]
    elif invalid == "step_order":
        job(case)["steps"].reverse()
    elif invalid == "outcome":
        case.route.side_effect = ValueError("Sensitive raw details")
    else:
        route(case, "completed")
    result = quarantine(case, "invalid_workflow" if invalid in ("missing", "version") else "inconsistent_execution")
    assert "Sensitive raw details" not in result.error.message
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("ticket_status", ["open", "in_progress", "closed"])
def test_idle_ticket_needs_no_recovery(case, ticket_status):
    case.state.data["ticket"].update(status=ticket_status,
                                    closure_reason="cancelled" if ticket_status == "closed" else None)
    result = assess(case, "recovery_not_required")
    assert result.state_version == 5
    assert result.job_attempt_id is None
    assert result.error is None
    case.route.assert_called_once_with(case.workflow, StateData.model_validate(case.state.data).jobs[0])


@pytest.mark.parametrize("phase", ["before_step", "between_steps", "during_step", "during_second_step"])
def test_valid_lease_never_competes(case, phase):
    attempt = prepare_running(case, remaining=1, phase=phase)
    result = assess(case, "active_lease")
    assert result.job_attempt_id == attempt.id
    assert result.lease_expires_at == attempt.lease_expires_at
    assert result.recovery_config is None
    assert result.error is None


@pytest.mark.parametrize("phase,index", [("before_step", 0), ("between_steps", 1)])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
def test_expired_attempt_without_running_step(case, phase, index, remaining):
    attempt = prepare_running(case, remaining, phase)
    result = assess(case, "expired_attempt_without_running_step")
    assert result.job_attempt_id == attempt.id
    assert result.step_key == case.workflow.steps[index].key
    assert result.error.code == "lease_expired"
    assert result.source_step_run_id is None
    assert result.recovery_config is None  # separate claim/start budget


@pytest.mark.parametrize("phase,index", [("during_step", 0), ("during_second_step", 1)])
def test_interrupted_step_preserves_pinned_policy(case, phase, index):
    attempt = prepare_running(case, phase=phase)
    result = assess(case, "expired_attempt_with_running_step")
    assert result.job_attempt_id == attempt.id
    assert result.source_step_run_id == case.runs[-1].id
    assert result.step_key == case.workflow.steps[index].key
    assert result.recovery_config == case.workflow.steps[index].get_recovery_config()
    assert result.error.code == "lease_expired"


def test_legacy_workflow_defaults_to_manual(case):
    data = case.workflow.model_dump(mode="json", exclude_none=True)
    data["schema_version"] = 2
    for step in data["steps"]:
        step.pop("recovery")
    case.workflow = WorkflowDefinition.model_validate(data)
    case.definitions.all.return_value = [(case.workflow_id, data)]
    prepare_running(case, phase="during_step")
    result = assess(case, "expired_attempt_with_running_step")
    assert result.recovery_config == RecoveryConfig()


@pytest.mark.parametrize("status", ["completed", "declined", "waiting", "failed"])
@pytest.mark.parametrize("remaining", [-1, 1], ids=["expired", "owned"])
def test_stopping_job_with_unfinished_attempt(case, status, remaining):
    attempt, run = prepare_stopping(case, status, remaining=remaining)
    result = assess(case, "expired_attempt_pending_finalisation" if remaining < 0 else "active_lease")
    assert result.job_attempt_id == attempt.id
    assert result.recovery_config is None
    if remaining < 0:
        assert result.source_step_run_id == run.id
        assert result.step_key == run.step_key
    # The real JobFlow router normally trusts terminal Job summaries;
    # assessment explicitly passes a running copy so it replays the path.
    replay = case.route.call_args.args[1]
    if status in ("completed", "declined", "failed"):
        assert replay.status == "running"
        assert replay.outcome is None


@pytest.mark.parametrize("status", ["completed", "declined", "waiting", "failed"])
def test_ended_attempt_at_stopping_point_needs_no_recovery(case, status):
    prepare_stopping(case, status, attempt_ended=True)
    assess(case, "recovery_not_required")


@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_closed_ticket_stale_attempt_cleanup_does_not_reopen(case, status):
    prepare_stopping(case, status)
    case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    assess(case, "expired_attempt_pending_finalisation")
    assert case.state.data["ticket"]["status"] == "closed"


@pytest.mark.parametrize("problem", ["duplicate_attempt", "wrong_purpose", "missing_expiry",
                                     "inconsistent_ended_at", "invalid_status", "no_owner",
                                     "ended_owner", "unselected_run", "missing_run", "wrong_step",
                                     "wrong_run_status", "wrong_outcome", "wrong_operation_key",
                                     "wrong_attempt", "duplicate_run_ref", "first_attempt_missing_history",
                                     "closed_ticket"])
def test_inconsistent_execution_quarantined(case, problem):
    attempt = prepare_running(case, phase="during_step")
    run = case.runs[0]
    if problem == "duplicate_attempt":
        add_attempt(case, attempt_no=2)
    elif problem == "wrong_purpose":
        attempt.purpose = "reconciliation"
    elif problem == "missing_expiry":
        attempt.lease_expires_at = None
    elif problem == "inconsistent_ended_at":
        attempt.ended_at = case.now
    elif problem == "invalid_status":
        attempt.status = "unknown"
    elif problem == "no_owner":
        case.attempts.clear()
    elif problem == "ended_owner":
        attempt.status, attempt.ended_at = "failed", case.now
    elif problem == "unselected_run":
        add_run(case, attempt, index=1, status="completed", select_run=False)
    elif problem == "missing_run":
        case.runs.clear()
    elif problem == "wrong_step":
        run.step_key = "generate_quote"
    elif problem == "wrong_run_status":
        run.status, run.ended_at = "failed", case.now
    elif problem == "wrong_outcome":
        run.outcome = "valid"
    elif problem == "wrong_operation_key":
        run.operation_key = "unrelated"
    elif problem == "wrong_attempt":
        run.job_attempt_id = uuid4()
    elif problem == "duplicate_run_ref":
        job(case)["steps"][1].update(status="completed", step_run_id=str(run.id))
    elif problem == "first_attempt_missing_history":
        # The current attempt claims to be the first, but its selected prefix
        # belongs to another attempt. No replay/reset is authorised.
        prior = add_attempt(case, status="completed", attempt_no=2)
        run.job_attempt_id = prior.id
        run.status, run.ended_at, run.outcome = "completed", case.now, "valid"
        job(case)["steps"][0].update(status="completed", outcome="valid")
        route(case, "ready", 1)
    else:
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    quarantine(case)


def test_running_job_without_attempt_or_step_is_not_a_new_claim(case):
    job(case)["status"] = "running"
    quarantine(case, message="no unfinished JobAttempt")


def test_idle_job_with_historical_attempt_requires_review(case):
    add_attempt(case, status="failed")
    quarantine(case, message="Idle Job has existing attempt history")


@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_stopping_point_must_come_from_current_attempt(case, status):
    attempt, _ = prepare_stopping(case, status, attempt_ended=True)
    add_attempt(case, attempt_no=2)
    quarantine(case, message="stopping result")


def add_successor(case):
    successor = uuid4()
    next_job = {"id": str(successor), "workflow_id": str(case.workflow_id), "status": "idle",
                "steps": [{"key": step.key, "status": "idle"} for step in case.workflow.steps]}
    case.state.data["jobs"].append(next_job)
    case.plan.all.return_value.append((successor, case.workflow_id))
    original = case.route.return_value
    case.route.side_effect = lambda workflow, progress: (
        original if progress.id == case.job_id else SimpleNamespace(
            status="ready", step=workflow.steps[0], job_outcome=None)
    )
    return successor


def test_stale_predecessor_is_discovered_before_idle_successor(case):
    attempt, _ = prepare_stopping(case, "completed")
    add_successor(case)
    result = assess(case, "expired_attempt_pending_finalisation")
    assert result.job_id == case.job_id
    assert result.job_attempt_id == attempt.id
    # Same Workflow used twice; it is fetched in a single query.
    assert case.session.execute.call_count == 3


def test_successor_cannot_start_after_decline(case):
    prepare_stopping(case, "declined", attempt_ended=True)
    add_successor(case)
    case.state.data["jobs"][1]["status"] = "running"
    quarantine(case, message="out of Ticket execution order")


def test_successor_started_before_stale_predecessor_released(case):
    prepare_stopping(case, "completed")
    add_successor(case)
    case.state.data["jobs"][1]["status"] = "running"
    quarantine(case, message="different Job")


def test_selected_run_from_other_job_is_not_valid_lineage(case):
    attempt, _ = prepare_stopping(case, "completed")
    successor = add_successor(case)
    attempt.job_id = successor
    quarantine(case)


def test_sql_queries_are_scoped_and_locked_before_clock(case):
    attempt = prepare_running(case, phase="during_second_step")
    assess(case, "expired_attempt_with_running_step")
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [method for method, _ in reads] == [
        "execute", "scalar", "execute", "execute", "scalars", "scalars", "scalar",
    ]
    ticket, state, jobs, workflows, attempts, runs, clock = [sql(query) for _, query in reads]
    assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in ticket
    assert "FOR UPDATE" in ticket
    assert "NEATJOY.STATES" in state and "FOR UPDATE" in state
    assert "NEATJOY.JOBS.TICKET_ID =" in jobs
    assert "NEATJOY.WORKFLOWS.ID IN" in workflows
    assert "FOR UPDATE OF JOB_ATTEMPTS" in attempts.replace("NEATJOY.", "")
    assert "ORDER BY NEATJOY.JOB_ATTEMPTS.ID" in attempts
    assert "NEATJOY.JOB_ATTEMPTS.JOB_ID IN" in attempts
    assert "FOR UPDATE OF STEP_RUNS" in runs.replace("NEATJOY.", "")
    assert "ORDER BY NEATJOY.STEP_RUNS.ID" in runs
    assert "NEATJOY.STEP_RUNS.JOB_ATTEMPT_ID IN" in runs
    assert "NEATJOY.STEP_RUNS.ID IN" in runs
    assert "NEATJOY.STEP_RUNS.ENDED_AT IS NULL" in runs
    assert "CLOCK_TIMESTAMP()" in clock
    for idx in (0, 1, 4, 5):
        assert reads[idx][1].get_execution_options()["populate_existing"] is True
    assert set(reads[0][1].compile(dialect=postgresql.dialect()).params.values()) == {case.ticket_id}
    run_params = reads[5][1].compile(dialect=postgresql.dialect()).params.values()
    assert any(isinstance(value, (list, set)) and set(value) == {attempt.id} for value in run_params)
    case.session.no_autoflush.__enter__.assert_called_once()
    case.session.no_autoflush.__exit__.assert_called_once()


@pytest.mark.parametrize("phase", ["ticket", "state", "history", "clock"])
def test_database_errors_propagate_without_quarantine(case, phase):
    prepare_running(case, phase="during_step")
    error = OperationalError("SELECT", {}, RuntimeError("connection failure"))
    if phase == "ticket":
        case.session.execute.side_effect = error
    elif phase == "state":
        case.session.scalar.side_effect = error
    elif phase == "history":
        case.session.scalars.side_effect = error
    else:
        case.session.scalar.side_effect = [case.state, error]
    with pytest.raises(OperationalError):
        case.service.assess(case.ticket_id)
    assert_no_writes(case)


def test_previously_completed_job_and_idle_successor_need_no_recovery(case):
    prepare_stopping(case, "completed", attempt_ended=True)
    add_successor(case)
    assess(case, "recovery_not_required")


def test_interrupted_later_attempt_preserves_completed_prefix(case):
    # Synthetic history representing a previously completed prefix. This is
    # assessment only; no waiting/resumption or retry claim is implemented.
    job(case)["status"] = "running"
    prior = add_attempt(case, status="failed")
    completed_run = add_run(case, prior, status="completed", outcome="valid")
    current = add_attempt(case, attempt_no=2)
    interrupted_run = add_run(case, current, index=1)
    route(case, "recovery_required", 1)
    result = assess(case, "expired_attempt_with_running_step")
    assert result.source_step_run_id == interrupted_run.id
    assert result.job_attempt_id == current.id
    assert job(case)["steps"][0]["step_run_id"] == str(completed_run.id)
    assert job(case)["steps"][0]["status"] == "completed"


# Recovery finalisation of an expired Attempt whose Job already stopped.
# Keep all assessment tests above intact. The caller owns the transaction;
# these tests exercise ORM attributes and compiled SQL, not real commits.


@pytest.fixture
def clean_case(case):
    case.session.new = set()
    case.session.dirty = set()
    case.session.deleted = set()
    return case


def finalisation_arguments(case, attempt):
    return dict(ticket_id=case.ticket_id, job_attempt_id=attempt.id,
                expected_state_version=case.state.version)


def reset_inspection(case):
    """Model a subsequent inspection reading the current persisted rows."""
    case.session.reset_mock()
    case.session.execute.side_effect = [case.block_read, case.plan, case.definitions]
    case.session.scalar.side_effect = [case.state, case.now, 3]
    attempt_read, run_read = Mock(), Mock()
    attempt_read.all.return_value = case.attempts
    run_read.all.return_value = case.runs
    case.session.scalars.side_effect = [attempt_read, run_read]
    case.route.reset_mock()


def finalise_and_verify(case, attempt):
    before_state = deepcopy(vars(case.state))
    before_block = deepcopy(case.ticket.execution_block)
    before_runs = snapshot(case.runs)
    before_attempts = snapshot(case.attempts)

    result = case.service.finalise_pending_attempt(**finalisation_arguments(case, attempt))
    assert result == FinalisedJobAttempt(attempt.id, attempt.job_id, "failed", case.now)
    expected = deepcopy(before_attempts)
    saved = next(row for row in expected if row["id"] == attempt.id)
    saved.update(status="failed", ended_at=case.now,
                 error_json={"code": "lease_expired", "message": "Execution lease has expired."})
    assert snapshot(case.attempts) == expected
    assert snapshot(case.runs) == before_runs
    assert vars(case.state) == before_state
    assert case.ticket.execution_block == before_block
    case.session.flush.assert_called_once_with()
    for method in ("add", "add_all", "delete", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    # No redundant re-read of already locked history, and DB time was
    # sampled only after the final StepRun lock.
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [method for method, _ in reads] == [
        "execute", "scalar", "execute", "execute", "scalars", "scalars", "scalar",
    ]
    assert "FOR UPDATE" in sql(reads[0][1])
    assert "FOR UPDATE" in sql(reads[1][1])
    assert "FOR UPDATE OF JOB_ATTEMPTS" in sql(reads[4][1]).replace("NEATJOY.", "")
    assert "FOR UPDATE OF STEP_RUNS" in sql(reads[5][1]).replace("NEATJOY.", "")
    assert "CLOCK_TIMESTAMP()" in sql(reads[6][1])
    return result


def reject_finalisation(case, args, error_type, message, *, operation=None):
    before_state = deepcopy(vars(case.state))
    before_block = deepcopy(case.ticket.execution_block)
    before_attempts, before_runs = snapshot(case.attempts), snapshot(case.runs)
    if operation is None:
        operation = case.service.finalise_pending_attempt
    with pytest.raises(error_type, match=message):
        operation(**args)
    assert vars(case.state) == before_state
    assert case.ticket.execution_block == before_block
    assert snapshot(case.attempts) == before_attempts
    assert snapshot(case.runs) == before_runs
    assert_no_writes(case)


@pytest.mark.parametrize("status", ["completed", "declined", "waiting", "failed"])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
def test_recover_pending_finalisation(clean_case, status, remaining):
    case = clean_case
    attempt, run = prepare_stopping(case, status, remaining=remaining)
    # Preserve prior business diagnostics and published output selections.
    if status == "failed":
        run.error_json = {"code": "handler_error", "message": "Definitive failure."}
    else:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    finalise_and_verify(case, attempt)
    assert job(case)["status"] == ("completed" if status == "declined" else status)


@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_recover_pending_finalisation_on_closed_ticket(clean_case, status):
    case = clean_case
    attempt, _ = prepare_stopping(case, status)
    case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    finalise_and_verify(case, attempt)
    assert case.state.data["ticket"]["status"] == "closed"
    assert case.state.data["ticket"]["closure_reason"] == "cancelled"


def test_recover_expired_predecessor_preserves_idle_successor(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    successor = add_successor(case)
    finalise_and_verify(case, attempt)
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"
    reset_inspection(case)
    assess(case, "recovery_not_required")


def test_recover_later_attempt_preserves_prior_completed_history(clean_case):
    case = clean_case
    job(case)["status"] = "completed"
    prior = add_attempt(case, status="failed", attempt_no=1)
    add_run(case, prior, status="completed", outcome="valid")
    current = add_attempt(case, attempt_no=2)
    add_run(case, current, index=1, status="completed")
    route(case, "completed")
    finalise_and_verify(case, current)


@pytest.mark.parametrize("invalid", ["ticket_id", "job_attempt_id"])
def test_recover_finalisation_requires_uuid(clean_case, invalid):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    args = finalisation_arguments(case, attempt)
    args[invalid] = str(args[invalid])
    reject_finalisation(case, args, TypeError, invalid)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("version", [None, True, 0, -1, 1.5, "5"])
def test_recover_finalisation_requires_valid_version(clean_case, version):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    args = finalisation_arguments(case, attempt)
    args["expected_state_version"] = version
    reject_finalisation(case, args, ValueError, "expected_state_version")
    case.session.execute.assert_not_called()


def test_recover_finalisation_requires_transaction(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    case.session.in_transaction.return_value = False
    reject_finalisation(case, finalisation_arguments(case, attempt), RuntimeError, "active transaction")
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("pending", ["new", "dirty", "deleted"])
def test_recover_finalisation_requires_clean_session(clean_case, pending):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    setattr(case.session, pending, {object()})
    reject_finalisation(case, finalisation_arguments(case, attempt), RuntimeError, "clean Session")
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("field,message", [
    ("job_attempt_id", "Recovery JobAttempt mismatch"),
    ("expected_state_version", "State version mismatch"),
])
def test_recover_finalisation_rejects_changed_snapshot(clean_case, field, message):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    args = finalisation_arguments(case, attempt)
    args[field] = uuid4() if field == "job_attempt_id" else case.state.version - 1
    reject_finalisation(case, args, ValueError, message)


@pytest.mark.parametrize("phase", ["before_step", "between_steps", "during_step", "during_second_step"])
def test_recover_finalisation_does_not_abandon_unresolved_job(clean_case, phase):
    case = clean_case
    attempt = prepare_running(case, phase=phase)
    expected = ("expired_attempt_without_running_step" if phase in ("before_step", "between_steps")
                else "expired_attempt_with_running_step")
    reject_finalisation(case, finalisation_arguments(case, attempt), ValueError, expected)


@pytest.mark.parametrize("policy", ["manual", "reconcile", "retry"])
def test_recover_finalisation_respects_block(clean_case, policy):
    case = clean_case
    attempt, run = prepare_stopping(case, "completed")
    block = ExecutionBlock(id=uuid4(), policy=policy, created_at=case.now, job_id=case.job_id,
                           step_key=run.step_key, source_step_run_id=run.id,
                           error=ErrorData(code="external_result_unknown", message="Fixture block."))
    case.ticket.execution_block = block.model_dump(mode="json")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_finalisation(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("problem", ["invalid_block", "invalid_state", "invalid_lineage",
                                     "running_run", "reconciliation", "multiple_attempts"])
def test_recover_finalisation_rejects_quarantine(clean_case, problem):
    case = clean_case
    attempt, run = prepare_stopping(case, "completed")
    if problem == "invalid_block":
        case.ticket.execution_block = {}
        case.block_read.one_or_none.return_value = (case.ticket, True)
    elif problem == "invalid_state":
        case.state.data = {}
    elif problem == "invalid_lineage":
        run.operation_key = "unrelated"
    elif problem == "running_run":
        run.status, run.ended_at = "running", None
    elif problem == "reconciliation":
        attempt.purpose = "reconciliation"
    else:
        add_attempt(case, attempt_no=2)
    reject_finalisation(case, finalisation_arguments(case, attempt), ValueError, "quarantine_required")


def test_recover_finalisation_rejects_missing_ticket(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    case.block_read.one_or_none.return_value = None
    reject_finalisation(case, finalisation_arguments(case, attempt), LookupError, "Ticket not found")


def test_recover_finalisation_rejects_uninitialised_ticket(clean_case):
    case = clean_case
    case.session.scalar.side_effect = [None]
    case.plan.all.return_value = []
    reject_finalisation(case, dict(ticket_id=case.ticket_id, job_attempt_id=uuid4(),
                                   expected_state_version=5), ValueError, "not_initialised")


def test_recover_finalisation_rejects_active_lease_after_fresh_inspection(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    stale = assess(case, "expired_attempt_pending_finalisation")
    # Model an earlier observation becoming stale: the new locked read is
    # authoritative, regardless of how the fixture's lease was changed.
    reset_inspection(case)
    attempt.lease_expires_at = case.now + timedelta(seconds=60)
    reject_finalisation(case, dict(ticket_id=stale.ticket_id, job_attempt_id=stale.job_attempt_id,
                                   expected_state_version=stale.state_version), ValueError, "active_lease")


def test_duplicate_recovery_finalisation_does_not_overwrite_history(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "waiting")
    finalise_and_verify(case, attempt)
    reset_inspection(case)
    reject_finalisation(case, finalisation_arguments(case, attempt), ValueError, "recovery_not_required")


@pytest.mark.parametrize("problem", ["attempt_in_future", "run_before_attempt", "run_end_before_start",
                                     "run_end_in_future"])
def test_recover_finalisation_rejects_inconsistent_times(clean_case, problem):
    case = clean_case
    attempt, run = prepare_stopping(case, "waiting")
    if problem == "attempt_in_future":
        attempt.started_at = case.now + timedelta(seconds=1)
    elif problem == "run_before_attempt":
        run.started_at = attempt.started_at - timedelta(seconds=1)
    elif problem == "run_end_before_start":
        run.ended_at = run.started_at - timedelta(seconds=1)
    else:
        run.ended_at = case.now + timedelta(seconds=1)
    reject_finalisation(case, finalisation_arguments(case, attempt), ValueError,
                        "end time conflicts with execution history")


def test_recover_finalisation_database_failure_propagates(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    case.session.scalar.side_effect = [case.state, OperationalError("SELECT", {}, RuntimeError("clock failure"))]
    reject_finalisation(case, finalisation_arguments(case, attempt), OperationalError, "clock failure")


def test_recover_finalisation_flush_failure_propagates(clean_case):
    case = clean_case
    attempt, _ = prepare_stopping(case, "completed")
    before_state = deepcopy(vars(case.state))
    before_runs = snapshot(case.runs)
    case.session.flush.side_effect = RuntimeError("injected recovery flush failure")
    with pytest.raises(RuntimeError, match="injected recovery flush failure"):
        case.service.finalise_pending_attempt(**finalisation_arguments(case, attempt))
    # The mock cannot roll back the staged Attempt. The real caller must
    # roll back its transaction; the service must not report success.
    assert vars(case.state) == before_state
    assert snapshot(case.runs) == before_runs
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Expired attempts before a Step starts or between completed Steps.
# These tests verify both writes are staged before the single explicit
# flush; actual transaction atomicity must also be tested in PostgreSQL.


def boundary_operation(case):
    return case.service.finalise_expired_attempt_without_running_step


def allow_block_write(case):
    # The second Ticket read reuses the existing locked non-overwrite guard.
    case.session.execute.side_effect = [
        case.block_read, case.plan, case.definitions, case.block_read,
    ]


def reject_boundary(case, args, error_type, message):
    reject_finalisation(case, args, error_type, message, operation=boundary_operation(case))


def finalise_blocked_and_verify(case, attempt, index, *, source_run=None, policy="manual",
                                step_budget_counted=False):
    before_state = deepcopy(vars(case.state))
    expected_runs = snapshot(case.runs)
    expected_attempts = snapshot(case.attempts)
    expected_error = {"code": "lease_expired", "message": "Execution lease has expired."}
    block_id = uuid4()
    expected_block = ExecutionBlock(
        id=block_id, job_id=attempt.job_id, step_key=case.workflow.steps[index].key,
        source_step_run_id=source_run.id if source_run is not None else None,
        error=ErrorData.model_validate(expected_error), policy=policy, created_at=case.now,
    ).model_dump(mode="json")
    saved = next(row for row in expected_attempts if row["id"] == attempt.id)
    saved.update(status="failed", ended_at=case.now, error_json=expected_error)
    operation = boundary_operation(case)
    if source_run is not None:
        saved_run = next(row for row in expected_runs if row["id"] == source_run.id)
        saved_run.update(status="failed", ended_at=case.now, error_json=expected_error)
        operation = case.service.finalise_expired_attempt_with_running_step
    allow_block_write(case)

    def verify_staged():
        # All required guard and history changes must exist before the first explicit
        # flush. Neither the attempt nor the guard is committed independently.
        assert case.ticket.execution_block == expected_block
        assert snapshot(case.attempts) == expected_attempts
        assert snapshot(case.runs) == expected_runs
        assert vars(case.state) == before_state

    case.session.flush.side_effect = verify_staged
    with patch("services.job_recovery.uuid4", return_value=block_id) as allocate_id:
        result = operation(**finalisation_arguments(case, attempt))
    allocate_id.assert_called_once_with()
    assert result == FinalisedJobAttempt(attempt.id, attempt.job_id, "failed", case.now)
    verify_staged()
    case.session.flush.assert_called_once_with()
    for method in ("add", "add_all", "delete", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    expected_reads = ["execute", "scalar", "execute", "execute", "scalars", "scalars", "scalar"]
    if source_run is None or step_budget_counted:
        expected_reads.append("scalar")  # Recovery budget count
        assert "COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" in sql(reads[7][1])
    expected_reads.append("execute")
    assert [method for method, _ in reads] == expected_reads
    # Exactly one inspection; only the block repository's guard re-reads
    # the already locked Ticket. No duplicate history or routing query.
    for idx in (0, len(reads) - 1):
        query = reads[idx][1]
        assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in sql(query)
        assert "FOR UPDATE" in sql(query)
        assert list(query.compile(dialect=postgresql.dialect()).params.values()) == [case.ticket_id]
    assert "CLOCK_TIMESTAMP()" in sql(reads[6][1])
    return result


@pytest.mark.parametrize("phase,index", [("before_step", 0), ("between_steps", 1)])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
def test_recover_expired_attempt_without_running_step(clean_case, phase, index, remaining):
    case = clean_case
    attempt = prepare_running(case, remaining=remaining, phase=phase)
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    finalise_blocked_and_verify(case, attempt, index)
    assert job(case)["status"] == "running"
    assert job(case)["steps"][index]["status"] == "idle"
    # The next Step's pinned retry/reconcile policy is not an authorisation
    # for continuation after a claim/start interruption.
    assert case.ticket.execution_block["policy"] == "manual"
    assert case.ticket.execution_block["source_step_run_id"] is None
    case.route.assert_called_once()


def test_recover_boundary_of_later_attempt_preserves_completed_prefix(clean_case):
    case = clean_case
    job(case)["status"] = "running"
    prior = add_attempt(case, status="failed", attempt_no=1)
    run = add_run(case, prior, status="completed", outcome="valid")
    current = add_attempt(case, attempt_no=2)
    route(case, "ready", 1)
    case.state.data["outputs"]["existing_output"] = str(uuid4())
    finalise_blocked_and_verify(case, current, 1)
    assert job(case)["steps"][0]["step_run_id"] == str(run.id)


def test_recover_boundary_does_not_advance_to_successor(clean_case):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    successor = add_successor(case)
    finalise_blocked_and_verify(case, attempt, 1)
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"


def test_recovered_boundary_is_blocked_and_cannot_be_recovered_twice(clean_case):
    case = clean_case
    attempt = prepare_running(case)
    finalise_blocked_and_verify(case, attempt, 0)
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block == ExecutionBlock.model_validate(case.ticket.execution_block)
    reset_inspection(case)
    reject_boundary(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")


@pytest.mark.parametrize("phase", ["during_step", "during_second_step"])
def test_boundary_recovery_cannot_close_running_step(clean_case, phase):
    attempt = prepare_running(clean_case, phase=phase)
    reject_boundary(clean_case, finalisation_arguments(clean_case, attempt), ValueError,
                    "expired_attempt_with_running_step")


@pytest.mark.parametrize("status", ["completed", "declined", "waiting", "failed"])
def test_boundary_recovery_cannot_handle_saved_stopping_point(clean_case, status):
    attempt, _ = prepare_stopping(clean_case, status)
    reject_boundary(clean_case, finalisation_arguments(clean_case, attempt), ValueError,
                    "expired_attempt_pending_finalisation")


@pytest.mark.parametrize("problem,message", [
    ("renewed", "active_lease"), ("wrong_attempt", "Recovery JobAttempt mismatch"),
    ("stale_version", "State version mismatch"), ("invalid_state", "quarantine_required"),
    ("wrong_purpose", "quarantine_required"), ("multiple_attempts", "quarantine_required"),
    ("closed_ticket", "quarantine_required"), ("malformed_block", "quarantine_required"),
    ("existing_block", "execution_blocked"),
])
def test_boundary_recovery_rechecks_fresh_inspection(clean_case, problem, message):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    stale = assess(case, "expired_attempt_without_running_step")
    reset_inspection(case)
    args = dict(ticket_id=stale.ticket_id, job_attempt_id=stale.job_attempt_id,
                expected_state_version=stale.state_version)
    if problem == "renewed":
        attempt.lease_expires_at = case.now + timedelta(seconds=60)
    elif problem == "wrong_attempt":
        args["job_attempt_id"] = uuid4()
    elif problem == "stale_version":
        case.state.version += 1
    elif problem == "invalid_state":
        case.state.data = {}
    elif problem == "wrong_purpose":
        attempt.purpose = "reconciliation"
    elif problem == "multiple_attempts":
        add_attempt(case, attempt_no=2)
    elif problem == "closed_ticket":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    else:
        case.ticket.execution_block = {} if problem == "malformed_block" else ExecutionBlock(
            error=ErrorData(code="invalid_state", message="Existing guard."),
            created_at=case.now,
        ).model_dump(mode="json")
        case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_boundary(case, args, ValueError, message)


@pytest.mark.parametrize("problem", ["attempt_in_future", "run_before_attempt", "run_end_before_start", "run_end_in_future"])
def test_boundary_recovery_rejects_inconsistent_times_before_staging(clean_case, problem):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    run = case.runs[0]
    if problem == "attempt_in_future":
        attempt.started_at = case.now + timedelta(seconds=1)
    elif problem == "run_before_attempt":
        run.started_at = attempt.started_at - timedelta(seconds=1)
    elif problem == "run_end_before_start":
        run.ended_at = run.started_at - timedelta(seconds=1)
    else:
        run.ended_at = case.now + timedelta(seconds=1)
    reject_boundary(case, finalisation_arguments(case, attempt), ValueError, "end time conflicts with execution history")
    assert case.session.execute.call_count == 3  # no block staging read


def test_boundary_recovery_requires_clean_transaction(clean_case):
    attempt = prepare_running(clean_case)
    clean_case.session.dirty = {object()}
    reject_boundary(clean_case, finalisation_arguments(clean_case, attempt), RuntimeError, "clean Session")
    clean_case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem", ["conflict", "missing_ticket", "database_error"])
def test_boundary_block_staging_failure_does_not_close_attempt(clean_case, problem):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    block_result = Mock()
    if problem == "conflict":
        # A competing change should be impossible under cooperating locks,
        # but the non-overwrite guard must still fail closed.
        block_result.one_or_none.return_value = (case.ticket, True)
        error_type, message = ValueError, "Ticket already has an execution block"
    elif problem == "missing_ticket":
        block_result.one_or_none.return_value = None
        error_type, message = LookupError, "Ticket not found"
    else:
        block_result = OperationalError("SELECT", {}, RuntimeError("block read failure"))
        error_type, message = OperationalError, "block read failure"
    case.session.execute.side_effect = [case.block_read, case.plan, case.definitions, block_result]
    reject_boundary(case, finalisation_arguments(case, attempt), error_type, message)


def test_boundary_flush_failure_propagates_and_requires_rollback(clean_case):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    before_state, before_runs = deepcopy(vars(case.state)), snapshot(case.runs)
    allow_block_write(case)

    def fail_flush():
        assert attempt.status == "failed"
        assert case.ticket.execution_block["policy"] == "manual"
        raise RuntimeError("injected atomic flush failure")

    case.session.flush.side_effect = fail_flush
    with pytest.raises(RuntimeError, match="injected atomic flush failure"):
        boundary_operation(case)(**finalisation_arguments(case, attempt))
    assert vars(case.state) == before_state
    assert snapshot(case.runs) == before_runs
    # Mock cannot simulate rollback; the caller must roll back both writes.
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


@pytest.mark.parametrize("change", ["job_id", "step_key", "source_step_run_id", "policy", "created_at", "error"])
def test_boundary_repository_requires_matching_block(clean_case, change):
    case = clean_case
    attempt = prepare_running(case)
    block = ExecutionBlock(id=uuid4(), job_id=case.job_id, step_key=case.workflow.steps[0].key,
                           created_at=case.now, error=ErrorData(code="lease_expired", message="Expired."))
    invalid = {"job_id": uuid4(), "step_key": None, "source_step_run_id": uuid4(),
               "policy": "reconcile", "created_at": case.now - timedelta(seconds=1),
               "error": ErrorData(code="handler_error", message="Wrong diagnostic.")}[change]
    block = block.model_copy(update={change: invalid})
    original = snapshot(case.attempts)
    with pytest.raises(ValueError, match="Invalid execution block|lease_expired diagnostics"):
        RecoveryRepository(case.session).stage_expired_attempt_without_running_step(
            attempt, ticket_id=case.ticket_id, runs=tuple(case.runs), ended_at=case.now, block=block,
        )
    assert snapshot(case.attempts) == original
    assert case.ticket.execution_block is None
    case.session.execute.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("status", ["running", "yielded", "failed"])
def test_boundary_repository_requires_completed_history(clean_case, status):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    run = case.runs[0]
    run.status = status
    run.ended_at = None if status == "running" else run.ended_at
    block = ExecutionBlock(id=uuid4(), job_id=case.job_id, step_key=case.workflow.steps[1].key,
                           created_at=case.now, error=ErrorData(code="lease_expired", message="Expired."))
    original = snapshot(case.attempts)
    with pytest.raises(ValueError, match="unfinished StepRun history|completed StepRun history"):
        RecoveryRepository(case.session).stage_expired_attempt_without_running_step(
            attempt, ticket_id=case.ticket_id, runs=tuple(case.runs), ended_at=case.now, block=block,
        )
    assert snapshot(case.attempts) == original
    assert case.ticket.execution_block is None
    case.session.execute.assert_not_called()
    assert_no_writes(case)


# Expired attempt with a running Step. Preserve selected logical progress;
# only the original unfinished history and its block change in this transaction.


def running_operation(case):
    return case.service.finalise_expired_attempt_with_running_step


def reject_running(case, args, error_type, message):
    reject_finalisation(case, args, error_type, message, operation=running_operation(case))


def configure_recovery(case, index, policy):
    definition = case.workflow.model_dump(mode="json", exclude_none=True)
    if policy == "legacy":
        definition["schema_version"] = 2
        for step in definition["steps"]:
            step.pop("recovery", None)
    elif policy == "default":
        definition["steps"][index].pop("recovery", None)
    else:
        definition["steps"][index]["recovery"] = {"policy": policy}
        if policy == "retry":
            definition["steps"][index]["recovery"].update(max_retries=2, retry_delay_seconds=15)
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.definitions.all.return_value = [(case.workflow_id, definition)]


@pytest.mark.parametrize("phase,index", [("during_step", 0), ("during_second_step", 1)])
@pytest.mark.parametrize("policy,block_policy", [("manual", "manual"), ("retry", "manual"), ("reconcile", "manual")])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
def test_recover_expired_attempt_with_running_step(clean_case, phase, index, policy, block_policy, remaining):
    case = clean_case
    configure_recovery(case, index, policy)
    attempt = prepare_running(case, remaining=remaining, phase=phase)
    source = case.runs[-1]
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    finalise_blocked_and_verify(case, attempt, index, source_run=source, policy=block_policy)
    assert job(case)["status"] == "running"
    assert job(case)["steps"][index]["status"] == "running"
    assert job(case)["steps"][index]["step_run_id"] == str(source.id)
    assert job(case)["steps"][index]["outcome"] is None
    assert attempt.error_json == source.error_json
    assert attempt.error_json is not source.error_json
    assert case.ticket.execution_block["error"] is not source.error_json
    assert case.route.call_count == 1
    # Pinned Workflow and retry budget configuration are not rewritten.
    assert case.workflow == WorkflowDefinition.model_validate(case.definitions.all.return_value[0][1])


@pytest.mark.parametrize("policy", ["legacy", "default"])
def test_recover_running_step_without_explicit_policy(clean_case, policy):
    configure_recovery(clean_case, 0, policy)
    attempt = prepare_running(clean_case, phase="during_step")
    finalise_blocked_and_verify(clean_case, attempt, 0, source_run=clean_case.runs[-1])
    assert clean_case.ticket.execution_block["policy"] == "manual"


def test_recover_later_running_attempt_preserves_completed_prefix(clean_case):
    case = clean_case
    job(case)["status"] = "running"
    prior = add_attempt(case, status="failed", attempt_no=1)
    completed = add_run(case, prior, status="completed", outcome="valid")
    current = add_attempt(case, attempt_no=2)
    source = add_run(case, current, index=1)
    route(case, "recovery_required", 1)
    case.state.data["outputs"]["existing_output"] = str(uuid4())
    finalise_blocked_and_verify(case, current, 1, source_run=source, policy="manual")
    assert job(case)["steps"][0]["step_run_id"] == str(completed.id)
    assert completed.status == "completed"


def test_recover_running_step_preserves_idle_successor(clean_case):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    successor = add_successor(case)
    finalise_blocked_and_verify(case, attempt, 1, source_run=case.runs[-1], policy="manual")
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"


def test_recovered_running_step_is_blocked_and_cannot_be_closed_twice(clean_case):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    source = case.runs[-1]
    finalise_blocked_and_verify(case, attempt, 1, source_run=source, policy="manual")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block.source_step_run_id == source.id
    assert finding.block.policy == "manual"
    reset_inspection(case)
    reject_running(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")


@pytest.mark.parametrize("phase", ["before_step", "between_steps"])
def test_running_step_recovery_cannot_handle_step_boundary(clean_case, phase):
    attempt = prepare_running(clean_case, phase=phase)
    reject_running(clean_case, finalisation_arguments(clean_case, attempt), ValueError,
                   "expired_attempt_without_running_step")


@pytest.mark.parametrize("status", ["completed", "declined", "waiting", "failed"])
def test_running_step_recovery_cannot_handle_saved_stopping_point(clean_case, status):
    attempt, _ = prepare_stopping(clean_case, status)
    reject_running(clean_case, finalisation_arguments(clean_case, attempt), ValueError,
                   "expired_attempt_pending_finalisation")


@pytest.mark.parametrize("problem,message", [
    ("renewed", "active_lease"), ("wrong_attempt", "Recovery JobAttempt mismatch"),
    ("stale_version", "State version mismatch"), ("invalid_state", "quarantine_required"),
    ("invalid_lineage", "quarantine_required"), ("wrong_purpose", "quarantine_required"),
    ("multiple_attempts", "quarantine_required"), ("closed_ticket", "quarantine_required"),
    ("malformed_block", "quarantine_required"), ("existing_block", "execution_blocked"),
])
def test_running_step_recovery_rechecks_fresh_inspection(clean_case, problem, message):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    stale = assess(case, "expired_attempt_with_running_step")
    reset_inspection(case)
    args = dict(ticket_id=stale.ticket_id, job_attempt_id=stale.job_attempt_id,
                expected_state_version=stale.state_version)
    if problem == "renewed":
        attempt.lease_expires_at = case.now + timedelta(seconds=60)
    elif problem == "wrong_attempt":
        args["job_attempt_id"] = uuid4()
    elif problem == "stale_version":
        case.state.version += 1
    elif problem == "invalid_state":
        case.state.data = {}
    elif problem == "invalid_lineage":
        case.runs[-1].operation_key = "unrelated"
    elif problem == "wrong_purpose":
        attempt.purpose = "reconciliation"
    elif problem == "multiple_attempts":
        add_attempt(case, attempt_no=2)
    elif problem == "closed_ticket":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    else:
        case.ticket.execution_block = {} if problem == "malformed_block" else ExecutionBlock(
            error=ErrorData(code="invalid_state", message="Existing guard."), created_at=case.now,
        ).model_dump(mode="json")
        case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_running(case, args, ValueError, message)


@pytest.mark.parametrize("problem", ["attempt_in_future", "source_before_attempt", "source_in_future",
                                     "run_end_before_start", "run_end_in_future"])
def test_running_step_recovery_rejects_inconsistent_times_before_staging(clean_case, problem):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    prior, source = case.runs
    if problem == "attempt_in_future":
        attempt.started_at = case.now + timedelta(seconds=1)
    elif problem == "source_before_attempt":
        source.started_at = attempt.started_at - timedelta(seconds=1)
    elif problem == "source_in_future":
        source.started_at = case.now + timedelta(seconds=1)
    elif problem == "run_end_before_start":
        prior.ended_at = prior.started_at - timedelta(seconds=1)
    else:
        prior.ended_at = case.now + timedelta(seconds=1)
    reject_running(case, finalisation_arguments(case, attempt), ValueError, "end time conflicts with execution history")
    assert case.session.execute.call_count == 3


@pytest.mark.parametrize("problem", ["conflict", "missing_ticket", "database_error"])
def test_running_step_block_staging_failure_does_not_close_history(clean_case, problem):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    block_result = Mock()
    if problem == "conflict":
        block_result.one_or_none.return_value = (case.ticket, True)
        error_type, message = ValueError, "Ticket already has an execution block"
    elif problem == "missing_ticket":
        block_result.one_or_none.return_value = None
        error_type, message = LookupError, "Ticket not found"
    else:
        block_result = OperationalError("SELECT", {}, RuntimeError("block read failure"))
        error_type, message = OperationalError, "block read failure"
    case.session.execute.side_effect = [case.block_read, case.plan, case.definitions, block_result]
    reject_running(case, finalisation_arguments(case, attempt), error_type, message)


def test_running_step_flush_failure_requires_rollback_of_all_three_writes(clean_case):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    source = case.runs[-1]
    before_state, before_prefix = deepcopy(vars(case.state)), snapshot(case.runs[:-1])
    allow_block_write(case)

    def fail_flush():
        assert attempt.status == source.status == "failed"
        assert attempt.ended_at == source.ended_at == case.now
        assert case.ticket.execution_block["source_step_run_id"] == str(source.id)
        raise RuntimeError("injected atomic flush failure")

    case.session.flush.side_effect = fail_flush
    with pytest.raises(RuntimeError, match="injected atomic flush failure"):
        running_operation(case)(**finalisation_arguments(case, attempt))
    assert vars(case.state) == before_state
    assert snapshot(case.runs[:-1]) == before_prefix
    # Actual rollback is caller-owned; mocked Session cannot implement it.
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("job_id", "Invalid execution block"), ("missing_key", "Invalid execution block"),
    ("wrong_key", "does not match the unfinished StepRun"),
    ("missing_source", "Invalid execution block"),
    ("wrong_source", "exactly one matching unfinished StepRun"),
    ("wrong_policy", "Invalid execution block"), ("created_at", "Invalid execution block"),
    ("error", "lease_expired diagnostics"),
    ("wrong_operation", "does not match the unfinished StepRun"),
    ("wrong_owner", "exactly one matching unfinished StepRun"),
    ("ended_source", "Source StepRun is not an unfinished execution"),
    ("running_with_end", "Source StepRun is not an unfinished execution"),
    ("running_with_outcome", "Source StepRun is not an unfinished execution"),
    ("running_with_error", "Source StepRun is not an unfinished execution"),
    ("other_running", "unfinished StepRun history"),
    ("other_failed", "completed StepRun history"),
    ("duplicate_source", "exactly one matching unfinished StepRun"),
    ("no_history", "exactly one matching unfinished StepRun"),
])
def test_running_step_repository_rejects_invalid_block_or_history(clean_case, problem, message):
    case = clean_case
    attempt = prepare_running(case, phase="during_second_step")
    prior, source = case.runs
    block = ExecutionBlock(id=uuid4(), job_id=case.job_id, step_key=source.step_key,
                           source_step_run_id=source.id, policy="reconcile", created_at=case.now,
                           error=ErrorData(code="lease_expired", message="Expired."))
    changes = {
        "job_id": {"job_id": uuid4()}, "missing_key": {"step_key": None},
        "wrong_key": {"step_key": prior.step_key}, "missing_source": {"source_step_run_id": None},
        "wrong_source": {"source_step_run_id": uuid4()}, "wrong_policy": {"policy": "unknown"},
        "created_at": {"created_at": case.now - timedelta(seconds=1)},
        "error": {"error": ErrorData(code="handler_error", message="Wrong diagnostic.")},
    }
    if problem in changes:
        block = block.model_copy(update=changes[problem])
    elif problem == "wrong_operation":
        source.operation_key = "unrelated"
    elif problem == "wrong_owner":
        source.job_attempt_id = uuid4()
    elif problem == "ended_source":
        source.status, source.ended_at = "completed", case.now
    elif problem == "running_with_end":
        source.ended_at = case.now
    elif problem == "running_with_outcome":
        source.outcome = "valid"
    elif problem == "running_with_error":
        source.error_json = {"code": "handler_error", "message": "Unexpected."}
    elif problem == "other_running":
        prior.status, prior.ended_at = "running", None
    elif problem == "other_failed":
        prior.status = "failed"
    elif problem == "duplicate_source":
        case.runs.append(source)
    else:
        case.runs.clear()
    before_attempts, before_runs = snapshot(case.attempts), snapshot(case.runs)
    with pytest.raises(ValueError, match=message):
        RecoveryRepository(case.session).stage_expired_attempt_with_running_step(
            attempt, ticket_id=case.ticket_id, runs=tuple(case.runs), ended_at=case.now, block=block,
        )
    assert snapshot(case.attempts) == before_attempts
    assert snapshot(case.runs) == before_runs
    assert case.ticket.execution_block is None
    case.session.execute.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("policy", ["manual", "reconcile"])
def test_legacy_block_is_still_a_read_only_hold(case, policy):
    fields = {} if policy == "manual" else dict(job_id=case.job_id,
                step_key="generate_quote", source_step_run_id=uuid4())
    legacy = ExecutionBlock(policy=policy, created_at=case.now,
                            error=ErrorData(code="lease_expired", message="Expired."), **fields)
    payload = legacy.model_dump(mode="json")
    del payload["id"]
    case.ticket.execution_block = payload
    case.block_read.one_or_none.return_value = (case.ticket, True)
    with patch("services.job_recovery.uuid4") as allocate_id:
        finding = assess(case, "execution_blocked")
    assert finding.block == legacy and finding.block.id is None
    allocate_id.assert_not_called()
    assert "id" not in case.ticket.execution_block


@pytest.mark.parametrize("phase", ["before_step", "during_step"])
def test_recovery_allocates_new_identity_for_manual_fallback(clean_case, phase):
    case = clean_case
    attempt = prepare_running(case, phase=phase)
    operation = boundary_operation(case) if phase == "before_step" else running_operation(case)
    allow_block_write(case)
    operation(**finalisation_arguments(case, attempt))
    block = ExecutionBlock.model_validate(case.ticket.execution_block)
    assert block.id is not None
    assert block.policy == "manual"
    assert block.created_at == case.now
    case.session.flush.assert_called_once_with()


# Recovery budget assessment is read-only. Exercise the real repository
# count query with mocked database results, separate from finalisation.


def budget_arguments(case, kind, step_key=None):
    return dict(ticket_id=case.ticket_id, job_id=case.job_id, kind=kind, step_key=step_key)


def budget_reads(case, kind, used, *, definition=None):
    case.session.execute.side_effect = [case.block_read]
    if kind == "job_reclaim":
        case.session.scalar.side_effect = [used]
    else:
        if definition is None:
            definition = case.workflow.model_dump(mode="json")
        case.session.scalar.side_effect = [definition, used]


def assert_budget_reads(case, kind, step_key):
    # Ticket row lock must precede all scoped reads, with no implicit flush.
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    expected = ["execute", "scalar"] if kind == "job_reclaim" else ["execute", "scalar", "scalar"]
    assert [method for method, _ in reads] == expected
    assert "FOR UPDATE" in sql(reads[0][1])
    assert "NEATJOY.TICKETS" in sql(reads[0][1])
    assert set(reads[0][1].compile(dialect=postgresql.dialect()).params.values()) == {case.ticket_id}
    if kind != "job_reclaim":
        query = reads[1][1]
        assert "NEATJOY.WORKFLOWS.DEFINITION" in sql(query)
        assert "NEATJOY.JOBS.WORKFLOW_ID = NEATJOY.WORKFLOWS.ID" in sql(query)
        assert "NEATJOY.JOBS.TICKET_ID =" in sql(query)
        assert "NEATJOY.JOBS.ID =" in sql(query)
        assert set(query.compile(dialect=postgresql.dialect()).params.values()) == {case.ticket_id, case.job_id}
    count = reads[-1][1]
    count_sql = sql(count)
    assert "COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" in count_sql
    assert "LEFT OUTER JOIN NEATJOY.RECOVERY_ACTIONS" in count_sql
    assert "NEATJOY.RECOVERY_ACTIONS.AUTHORISED_AT IS NOT NULL" in count_sql
    assert "NEATJOY.RECOVERY_ACTIONS.KIND =" in count_sql
    assert "NEATJOY.JOBS.TICKET_ID =" in count_sql and "NEATJOY.JOBS.ID =" in count_sql
    assert ("NEATJOY.RECOVERY_ACTIONS.STEP_KEY =" in count_sql) == (step_key is not None)
    expected_params = {case.ticket_id, case.job_id, kind}
    if step_key is not None:
        expected_params.add(step_key)
    assert set(count.compile(dialect=postgresql.dialect()).params.values()) == expected_params
    assert "NEATJOY.STATES" not in " ".join(sql(q) for _, q in reads)
    assert "NEATJOY.JOB_ATTEMPTS" not in count_sql and "NEATJOY.STEP_RUNS" not in count_sql
    assert_no_writes(case)
    case.route.assert_not_called()


@pytest.mark.parametrize("kind,index,limit,delay", [
    ("job_reclaim", None, 3, 15), ("step_retry", 0, 2, 15),
    ("reconciliation", 1, 3, 30),
])
@pytest.mark.parametrize("used", [0, 1, 2, 3, 5])
def test_recovery_budget_capacity(clean_case, kind, index, limit, delay, used):
    case = clean_case
    key = case.workflow.steps[index].key if index is not None else None
    before = deepcopy(vars(case.state))
    budget_reads(case, kind, used)
    budget = case.service.assess_recovery_budget(**budget_arguments(case, kind, key))
    assert budget == RecoveryBudgetAssessment(case.ticket_id, case.job_id, kind, key, limit, used, delay)
    assert budget.remaining_actions == max(0, limit - used)
    assert budget.exhausted is (used >= limit)
    assert vars(case.state) == before
    assert case.ticket.execution_block is None
    assert_budget_reads(case, kind, key)


@pytest.mark.parametrize("kind,key,limit,delay", [
    ("job_reclaim", None, 5, 12), ("reconciliation", "generate_quote", 2, 8),
    ("step_retry", "validate_request", 2, 15),
])
def test_recovery_budget_config_override(clean_case, kind, key, limit, delay):
    case = clean_case
    config = RecoveryBudgetConfig(claim_max_retries=5, claim_retry_delay_seconds=12,
                                  reconciliation_max_attempts=2, reconciliation_delay_seconds=8)
    case.service = JobRecoveryService(case.session, case.route, budget_config=config)
    budget_reads(case, kind, 1)
    result = case.service.assess_recovery_budget(**budget_arguments(case, kind, key))
    assert (result.max_actions, result.delay_seconds, result.remaining_actions) == (limit, delay, limit - 1)
    assert_budget_reads(case, kind, key)


@pytest.mark.parametrize("kind,key", [("job_reclaim", None), ("reconciliation", "generate_quote")])
def test_zero_worker_budget_disables_automatic_recovery_capacity(clean_case, kind, key):
    case = clean_case
    case.service = JobRecoveryService(case.session, case.route, budget_config=RecoveryBudgetConfig(
        claim_max_retries=0, reconciliation_max_attempts=0,
    ))
    budget_reads(case, kind, 0)
    budget = case.service.assess_recovery_budget(**budget_arguments(case, kind, key))
    assert budget.exhausted and budget.remaining_actions == 0
    assert_budget_reads(case, kind, key)


@pytest.mark.parametrize("policy", ["legacy", "default", "manual", "reconcile"])
def test_step_retry_with_no_pinned_retry_capacity(clean_case, policy):
    case = clean_case
    configure_recovery(case, 0, policy)
    budget_reads(case, "step_retry", 0)
    key = case.workflow.steps[0].key
    result = case.service.assess_recovery_budget(**budget_arguments(case, "step_retry", key))
    assert result.max_actions == result.delay_seconds == result.remaining_actions == 0
    assert result.exhausted
    assert_budget_reads(case, "step_retry", key)


def test_reconcile_policy_can_have_independent_execution_retry_budget(clean_case):
    case = clean_case
    definition = case.workflow.model_dump(mode="json")
    definition["steps"][1]["recovery"] = {"policy": "reconcile", "max_retries": 4, "retry_delay_seconds": 45}
    key = case.workflow.steps[1].key
    budget_reads(case, "step_retry", 2, definition=definition)
    budget = case.service.assess_recovery_budget(**budget_arguments(case, "step_retry", key))
    assert (budget.max_actions, budget.delay_seconds, budget.remaining_actions) == (4, 45, 2)
    # This is capacity only, not authority to replay after reconciliation.
    assert_budget_reads(case, "step_retry", key)


@pytest.mark.parametrize("policy", ["manual", "retry", "reconcile"])
def test_numeric_reconciliation_budget_is_not_a_policy_decision(clean_case, policy):
    case = clean_case
    configure_recovery(case, 0, policy)
    budget_reads(case, "reconciliation", 0)
    key = case.workflow.steps[0].key
    result = case.service.assess_recovery_budget(**budget_arguments(case, "reconciliation", key))
    assert result.remaining_actions == 3  # separate budget, not a permission flag
    assert_budget_reads(case, "reconciliation", key)


@pytest.mark.parametrize("policy", ["manual", "retry", "reconcile", "legacy"])
def test_budget_read_does_not_change_existing_block_or_execution(clean_case, policy):
    case = clean_case
    attempt = prepare_running(case, phase="during_step")
    run = case.runs[0]
    block = ExecutionBlock(id=None if policy == "legacy" else uuid4(),
                           job_id=case.job_id, step_key=run.step_key,
                           source_step_run_id=run.id,
                           policy="manual" if policy == "legacy" else policy,
                           error=ErrorData(code="lease_expired", message="Expired."), created_at=case.now)
    payload = block.model_dump(mode="json")
    if policy == "legacy":
        del payload["id"]
    case.ticket.execution_block = deepcopy(payload)
    case.block_read.one_or_none.return_value = (case.ticket, True)
    before_state, before_attempts, before_runs = deepcopy(vars(case.state)), snapshot(case.attempts), snapshot(case.runs)
    budget_reads(case, "step_retry", 0)
    result = case.service.assess_recovery_budget(**budget_arguments(case, "step_retry", run.step_key))
    assert result.remaining_actions == 2
    assert case.ticket.execution_block == payload
    assert vars(case.state) == before_state
    assert snapshot(case.attempts) == before_attempts and snapshot(case.runs) == before_runs
    assert_budget_reads(case, "step_retry", run.step_key)


def test_budget_rechecks_consumption_without_caching(clean_case):
    case = clean_case
    key = case.workflow.steps[0].key
    args = budget_arguments(case, "step_retry", key)
    budget_reads(case, "step_retry", 1)
    earlier = case.service.assess_recovery_budget(**args)
    case.session.reset_mock()
    budget_reads(case, "step_retry", 2)
    latest = case.service.assess_recovery_budget(**args)
    assert earlier.remaining_actions == 1 and latest.exhausted
    assert_budget_reads(case, "step_retry", key)


@pytest.mark.parametrize("field,value", [("ticket_id", "invalid"), ("job_id", None)])
def test_budget_requires_uuid_scope(clean_case, field, value):
    args = budget_arguments(clean_case, "job_reclaim")
    args[field] = value
    with pytest.raises(TypeError, match="must be UUIDs"):
        clean_case.service.assess_recovery_budget(**args)
    clean_case.session.execute.assert_not_called()
    assert_no_writes(clean_case)


@pytest.mark.parametrize("kind,key", [("unknown", None), (None, None), ("job_reclaim", "validate_request"),
                                       ("step_retry", None), ("reconciliation", None), ("step_retry", 1),
                                       ("reconciliation", ""), ("step_retry", "a" * 101)])
def test_budget_rejects_invalid_kind_or_scope(clean_case, kind, key):
    with pytest.raises(ValueError):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, kind, key))
    clean_case.session.execute.assert_not_called()
    assert_no_writes(clean_case)


def test_budget_requires_active_transaction(clean_case):
    clean_case.session.in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="active transaction"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "job_reclaim"))
    clean_case.session.execute.assert_not_called()
    assert_no_writes(clean_case)


@pytest.mark.parametrize("pending", ["new", "dirty", "deleted"])
def test_budget_requires_clean_session(clean_case, pending):
    setattr(clean_case.session, pending, {object()})
    with pytest.raises(RuntimeError, match="clean Session"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "job_reclaim"))
    clean_case.session.execute.assert_not_called()
    assert_no_writes(clean_case)


def test_budget_rejects_unknown_ticket(clean_case):
    clean_case.block_read.one_or_none.return_value = None
    budget_reads(clean_case, "job_reclaim", 0)
    with pytest.raises(LookupError, match="Ticket not found"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "job_reclaim"))
    clean_case.session.scalar.assert_not_called()
    assert_no_writes(clean_case)


@pytest.mark.parametrize("kind,key", [("job_reclaim", None), ("step_retry", "validate_request"),
                                       ("reconciliation", "generate_quote")])
def test_budget_rejects_missing_or_cross_ticket_job(clean_case, kind, key):
    case = clean_case
    case.session.execute.side_effect = [case.block_read]
    case.session.scalar.side_effect = [None]
    with pytest.raises(LookupError, match="Job"):
        case.service.assess_recovery_budget(**budget_arguments(case, kind, key))
    case.session.scalar.assert_called_once()
    assert_no_writes(case)


@pytest.mark.parametrize("kind", ["step_retry", "reconciliation"])
def test_budget_rejects_nonexistent_step(clean_case, kind):
    budget_reads(clean_case, kind, 0)
    with pytest.raises(ValueError, match="Step does not exist"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, kind, "missing_step"))
    clean_case.session.scalar.assert_called_once()
    assert_no_writes(clean_case)


def test_budget_rejects_invalid_pinned_definition(clean_case):
    budget_reads(clean_case, "step_retry", 0, definition={"schema_version": 999, "steps": []})
    with pytest.raises(ValueError):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "step_retry", "validate_request"))
    clean_case.session.scalar.assert_called_once()
    assert_no_writes(clean_case)


def test_budget_rejects_malformed_block_without_counting(clean_case):
    clean_case.ticket.execution_block = {}
    clean_case.block_read.one_or_none.return_value = (clean_case.ticket, True)
    budget_reads(clean_case, "job_reclaim", 0)
    with pytest.raises(ValueError):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "job_reclaim"))
    clean_case.session.scalar.assert_not_called()
    assert_no_writes(clean_case)


@pytest.mark.parametrize("used", [-1, True, 1.5])
def test_invalid_count_fails_closed(clean_case, used):
    budget_reads(clean_case, "job_reclaim", used)
    with pytest.raises(RuntimeError, match="Invalid authorised recovery action count"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "job_reclaim"))
    assert_no_writes(clean_case)


@pytest.mark.parametrize("phase", ["ticket", "workflow", "count"])
def test_budget_database_error_propagates(clean_case, phase):
    case = clean_case
    error = OperationalError("SELECT", {}, RuntimeError("database unavailable"))
    if phase == "ticket":
        case.session.execute.side_effect = error
    elif phase == "workflow":
        case.session.execute.side_effect = [case.block_read]
        case.session.scalar.side_effect = [error]
    else:
        budget_reads(case, "step_retry", error)
    with pytest.raises(OperationalError):
        case.service.assess_recovery_budget(**budget_arguments(case, "step_retry", "validate_request"))
    assert_no_writes(case)


def test_service_rejects_invalid_budget_config(clean_case):
    with pytest.raises(TypeError, match="budget_config must be RecoveryBudgetConfig"):
        JobRecoveryService(clean_case.session, clean_case.route, budget_config={})
    assert_no_writes(clean_case)


# Job reclaim scheduling. The actual repositories are exercised here with
# mocked query results. The caller owns the transaction and its rollback.


def schedule_reads(case, attempt, used):
    """Supply database results in lock/read order for one recovery schedule."""
    stored_block = Mock()
    stored_block.one_or_none.side_effect = lambda: (case.ticket, True)
    case.session.execute.side_effect = [
        case.block_read, case.plan, case.definitions, case.block_read, stored_block,
    ]
    # State, database clock, budget count, action existence, source owner.
    case.session.scalar.side_effect = [case.state, case.now, used, None, attempt.id]
    return stored_block


def assert_recovery_schedule(case, attempt, *, index, used, delay, source_run=None,
                             kind=None):
    before_state = deepcopy(vars(case.state))
    expected_runs = snapshot(case.runs)
    expected_attempts = snapshot(case.attempts)
    if kind is None:
        kind = "job_reclaim" if source_run is None else "step_retry"
    policy = "reconcile" if kind == "reconciliation" else "retry"
    source_id = source_run.id if source_run is not None else None
    operation = boundary_operation(case) if source_run is None else running_operation(case)
    expected_error = {"code": "lease_expired", "message": "Execution lease has expired."}
    next(row for row in expected_attempts if row["id"] == attempt.id).update(
        status="failed", ended_at=case.now, error_json=expected_error,
    )
    if source_run is not None:
        next(row for row in expected_runs if row["id"] == source_id).update(
            status="failed", ended_at=case.now, error_json=expected_error,
        )
    block_id, action_id = uuid4(), uuid4()
    expected_block = ExecutionBlock(
        id=block_id, job_id=case.job_id, step_key=case.workflow.steps[index].key,
        source_step_run_id=source_id, error=ErrorData.model_validate(expected_error),
        policy=policy, created_at=case.now,
    ).model_dump(mode="json")
    expected_action = RecoveryActionData(
        id=action_id, job_id=case.job_id, kind=kind,
        step_key=case.workflow.steps[index].key, execution_block_id=block_id,
        source_job_attempt_id=attempt.id, source_step_run_id=source_id, created_at=case.now,
        not_before=case.now + timedelta(seconds=delay),
    )
    schedule_reads(case, attempt, used)

    def verify_flush():
        assert case.ticket.execution_block == expected_block
        assert snapshot(case.attempts) == expected_attempts
        assert snapshot(case.runs) == expected_runs
        assert vars(case.state) == before_state
        if case.session.flush.call_count == 1:
            # The block and source Attempt must be visible to the later
            # scoped action validation, but neither is committed yet.
            case.session.add.assert_not_called()
        else:
            case.session.add.assert_called_once()
            inserted = case.session.add.call_args.args[0]
            assert isinstance(inserted, RecoveryAction)
            assert RecoveryActionData.model_validate(inserted, from_attributes=True) == expected_action

    case.session.flush.side_effect = verify_flush
    with patch("services.job_recovery.uuid4", side_effect=[block_id, action_id]) as allocate:
        result = operation(**finalisation_arguments(case, attempt))
    assert allocate.call_count == 2
    assert result == FinalisedJobAttempt(attempt.id, attempt.job_id, "failed", case.now)
    assert case.session.flush.call_count == 2
    verify_flush()
    for method in ("add_all", "delete", "begin", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [method for method, _ in reads] == [
        "execute", "scalar", "execute", "execute", "scalars", "scalars",
        "scalar", "scalar", "execute", "execute", "scalar", "scalar",
    ]
    count = reads[7][1]
    assert "COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" in sql(count)
    assert "AUTHORISED_AT IS NOT NULL" in sql(count)
    assert ("RECOVERY_ACTIONS.STEP_KEY =" in sql(count)) == (source_run is not None)
    count_params = {case.ticket_id, case.job_id, kind}
    if source_run is not None:
        count_params.add(source_run.step_key)
    assert set(count.compile(dialect=postgresql.dialect()).params.values()) == count_params
    assert "CLOCK_TIMESTAMP()" in sql(reads[6][1])
    assert "FOR UPDATE" in sql(reads[0][1])
    assert "FOR UPDATE" in sql(reads[8][1]) and "FOR UPDATE" in sql(reads[9][1])
    assert "FOR UPDATE OF RECOVERY_ACTIONS" in sql(reads[10][1]).replace("NEATJOY.", "")
    assert "NEATJOY.JOB_ATTEMPTS.ID" in sql(reads[11][1])
    source_params = {case.ticket_id, case.job_id, attempt.id}
    if source_run is not None:
        assert "NEATJOY.STEP_RUNS.JOB_ATTEMPT_ID = NEATJOY.JOB_ATTEMPTS.ID" in sql(reads[11][1])
        assert "NEATJOY.STEP_RUNS.STEP_KEY =" in sql(reads[11][1])
        source_params.update((source_id, source_run.step_key))
    assert set(reads[11][1].compile(dialect=postgresql.dialect()).params.values()) == source_params
    return expected_action


@pytest.mark.parametrize("phase,index", [("before_step", 0), ("between_steps", 1)])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
@pytest.mark.parametrize("used", [0, 2], ids=["unused", "last_available"])
def test_schedule_job_reclaim(clean_case, phase, index, remaining, used):
    case = clean_case
    attempt = prepare_running(case, remaining=remaining, phase=phase)
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    action = assert_recovery_schedule(case, attempt, index=index, used=used, delay=15)
    assert action.source_step_run_id is None
    assert action.target_job_attempt_id is action.target_step_run_id is None
    assert action.authorised_at is action.cancelled_at is None
    assert job(case)["steps"][index]["status"] == "idle"
    assert case.route.call_count == 1


@pytest.mark.parametrize("policy", ["manual", "retry", "reconcile", "legacy", "default"])
def test_job_reclaim_is_independent_of_next_step_policy(clean_case, policy):
    configure_recovery(clean_case, 0, policy)
    attempt = prepare_running(clean_case)
    assert_recovery_schedule(clean_case, attempt, index=0, used=0, delay=15)


@pytest.mark.parametrize("delay", [0, 1, 90])
def test_job_reclaim_uses_worker_configured_delay(clean_case, delay):
    case = clean_case
    case.service = JobRecoveryService(case.session, case.route, budget_config=RecoveryBudgetConfig(
        claim_max_retries=5, claim_retry_delay_seconds=delay,
    ))
    attempt = prepare_running(case)
    assert_recovery_schedule(case, attempt, index=0, used=4, delay=delay)


def test_job_reclaim_preserves_completed_prefix_from_previous_attempt(clean_case):
    case = clean_case
    job(case)["status"] = "running"
    prior = add_attempt(case, status="failed", attempt_no=1)
    completed = add_run(case, prior, status="completed", outcome="valid")
    current = add_attempt(case, attempt_no=2)
    route(case, "ready", 1)
    case.state.data["outputs"]["existing_output"] = str(uuid4())
    successor = add_successor(case)
    action = assert_recovery_schedule(case, current, index=1, used=1, delay=15)
    assert action.source_job_attempt_id == current.id
    assert job(case)["steps"][0]["step_run_id"] == str(completed.id)
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"


@pytest.mark.parametrize("maximum,used", [(0, 0), (3, 3), (2, 5)])
def test_job_reclaim_exhausted_or_disabled_leaves_manual_block(clean_case, maximum, used):
    case = clean_case
    case.service = JobRecoveryService(case.session, case.route, budget_config=RecoveryBudgetConfig(
        claim_max_retries=maximum,
    ))
    attempt = prepare_running(case, phase="between_steps")
    case.session.scalar.side_effect = [case.state, case.now, used]
    finalise_blocked_and_verify(case, attempt, 1)
    assert case.ticket.execution_block["policy"] == "manual"
    case.session.add.assert_not_called()


def test_duplicate_job_reclaim_notification_does_not_schedule_again(clean_case):
    case = clean_case
    attempt = prepare_running(case)
    action = assert_recovery_schedule(case, attempt, index=0, used=0, delay=15)
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block.id == action.execution_block_id
    reset_inspection(case)
    reject_boundary(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("policy", ["manual", "reconcile", "retry"])
def test_existing_block_never_automatically_promoted_by_job_reclaim(clean_case, policy):
    case = clean_case
    attempt = prepare_running(case)
    block = ExecutionBlock(
        id=uuid4(), job_id=case.job_id, step_key=case.workflow.steps[0].key,
        source_step_run_id=uuid4() if policy == "reconcile" else None,
        error=ErrorData(code="lease_expired", message="Expired."),
        policy=policy, created_at=case.now,
    )
    case.ticket.execution_block = block.model_dump(mode="json")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_boundary(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("used", [-1, True, 1.5, None])
def test_job_reclaim_invalid_count_rejected_before_writes(clean_case, used):
    case = clean_case
    attempt = prepare_running(case)
    case.session.scalar.side_effect = [case.state, case.now, used]
    error, message = (LookupError, "Job not found") if used is None else (
        RuntimeError, "Invalid authorised recovery action count",
    )
    reject_boundary(case, finalisation_arguments(case, attempt), error, message)


def test_job_reclaim_count_failure_rejected_before_writes(clean_case):
    case = clean_case
    attempt = prepare_running(case)
    error = OperationalError("SELECT", {}, RuntimeError("count unavailable"))
    case.session.scalar.side_effect = [case.state, case.now, error]
    reject_boundary(case, finalisation_arguments(case, attempt), OperationalError, "count unavailable")


def test_job_reclaim_invalid_schedule_rejected_before_writes(clean_case):
    case = clean_case
    case.service = JobRecoveryService(case.session, case.route, budget_config=RecoveryBudgetConfig(
        claim_retry_delay_seconds=10**15,
    ))
    attempt = prepare_running(case)
    case.session.scalar.side_effect = [case.state, case.now, 0]
    reject_boundary(case, finalisation_arguments(case, attempt), OverflowError, None)


@pytest.mark.parametrize("failure", ["missing_block", "duplicate_action", "wrong_source", "second_flush"])
def test_job_reclaim_scheduling_failure_requires_whole_transaction_rollback(clean_case, failure):
    case = clean_case
    attempt = prepare_running(case, phase="between_steps")
    before_state, before_runs = deepcopy(vars(case.state)), snapshot(case.runs)
    block_read = schedule_reads(case, attempt, 0)
    if failure == "missing_block":
        block_read.one_or_none.side_effect = None
        block_read.one_or_none.return_value = (case.ticket, False)
        error_type, message = ValueError, "execution block has changed"
    elif failure == "duplicate_action":
        case.session.scalar.side_effect = [case.state, case.now, 0, Mock()]
        error_type, message = ValueError, "already exists for execution block"
    elif failure == "wrong_source":
        case.session.scalar.side_effect = [case.state, case.now, 0, None, None]
        error_type, message = ValueError, "source execution reference"
    else:
        case.session.flush.side_effect = [None, RuntimeError("injected schedule flush failure")]
        error_type, message = RuntimeError, "injected schedule flush failure"
    with pytest.raises(error_type, match=message):
        boundary_operation(case)(**finalisation_arguments(case, attempt))
    # Mocked Sessions cannot restore flushed values; the caller must roll
    # back the entire transaction on any error, including the first flush.
    assert case.session.flush.call_count == (2 if failure == "second_flush" else 1)
    assert attempt.status == "failed"
    assert vars(case.state) == before_state and snapshot(case.runs) == before_runs
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    if failure != "second_flush":
        case.session.add.assert_not_called()


def test_job_reclaim_first_flush_failure_never_inserts_action(clean_case):
    case = clean_case
    attempt = prepare_running(case)
    schedule_reads(case, attempt, 0)
    case.session.flush.side_effect = RuntimeError("injected source flush failure")
    with pytest.raises(RuntimeError, match="injected source flush failure"):
        boundary_operation(case)(**finalisation_arguments(case, attempt))
    case.session.add.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def test_old_action_kind_is_not_accepted_by_budget_api(clean_case):
    with pytest.raises(ValueError, match="Invalid RecoveryAction kind"):
        clean_case.service.assess_recovery_budget(**budget_arguments(clean_case, "claim_retry"))
    clean_case.session.execute.assert_not_called()
    assert_no_writes(clean_case)


# Step retry scheduling. Capability and pinned policy are independent gates;
# the action is a durable pending schedule, never permission to run a handler.


def configure_step_retry(case, index, *, limit=2, delay=15):
    definition = case.workflow.model_dump(mode="json", exclude_none=True)
    # Deliberately use different Step and handler keys, so safety cannot be
    # inferred from the logical Step name or an unrelated registration.
    definition["steps"][index].update(
        handler="safe_test_handler",
        recovery={"policy": "retry", "max_retries": limit, "retry_delay_seconds": delay},
    )
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.definitions.all.return_value = [(case.workflow_id, definition)]


def attach_retry_registry(case, *, key=None, retry_safe=False):
    registry = HandlerRegistry()
    handler = Mock(side_effect=AssertionError("Recovery scheduling must not invoke a handler"))
    if key is not None:
        registry.register(key, handler, retry_safe=retry_safe)
    case.service = JobRecoveryService(case.session, case.route, handler_registry=registry)
    return handler


def prepare_step_retry(case, *, index=0, remaining=-1, limit=2, delay=15):
    configure_step_retry(case, index, limit=limit, delay=delay)
    handler = attach_retry_registry(case, key=case.workflow.steps[index].handler, retry_safe=True)
    attempt = prepare_running(case, remaining=remaining,
                              phase="during_step" if index == 0 else "during_second_step")
    return attempt, case.runs[-1], handler


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
@pytest.mark.parametrize("used", [0, 1], ids=["unused", "last_available"])
def test_schedule_step_retry(clean_case, index, remaining, used):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case, index=index, remaining=remaining)
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    action = assert_recovery_schedule(case, attempt, index=index, used=used, delay=15, source_run=source)
    assert action.kind == "step_retry"
    assert action.source_job_attempt_id == attempt.id
    assert action.source_step_run_id == source.id
    assert action.target_job_attempt_id is action.target_step_run_id is None
    assert action.authorised_at is action.cancelled_at is None
    assert source.status == attempt.status == "failed"
    assert job(case)["status"] == job(case)["steps"][index]["status"] == "running"
    assert job(case)["steps"][index]["step_run_id"] == str(source.id)
    assert case.route.call_count == 1
    handler.assert_not_called()


@pytest.mark.parametrize("delay", [0, 1, 90])
def test_step_retry_uses_pinned_delay_and_limit(clean_case, delay):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case, index=1, limit=5, delay=delay)
    action = assert_recovery_schedule(case, attempt, index=1, used=4, delay=delay, source_run=source)
    assert action.not_before == case.now + timedelta(seconds=delay)
    handler.assert_not_called()


@pytest.mark.parametrize("used", [2, 5])
def test_step_retry_exhausted_budget_leaves_manual_block(clean_case, used):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case)
    case.session.scalar.side_effect = [case.state, case.now, used]
    finalise_blocked_and_verify(case, attempt, 0, source_run=source, step_budget_counted=True)
    assert case.ticket.execution_block["policy"] == "manual"
    case.session.add.assert_not_called()
    handler.assert_not_called()


@pytest.mark.parametrize("registration", ["missing_registry", "unknown_handler", "unsafe", "step_key_only"])
def test_retry_policy_alone_never_schedules_step_retry(clean_case, registration):
    case = clean_case
    configure_step_retry(case, 0)
    handler = None
    if registration != "missing_registry":
        key = {"unknown_handler": "unrelated_handler", "unsafe": "safe_test_handler",
               "step_key_only": case.workflow.steps[0].key}[registration]
        handler = attach_retry_registry(case, key=key, retry_safe=registration != "unsafe")
    attempt = prepare_running(case, phase="during_step")
    # No count query is needed when capability is absent. Even a positive
    # budget must not make this route eligible.
    case.session.scalar.side_effect = [case.state, case.now]
    finalise_blocked_and_verify(case, attempt, 0, source_run=case.runs[-1])
    assert case.ticket.execution_block["policy"] == "manual"
    case.session.add.assert_not_called()
    if handler is not None:
        handler.assert_not_called()


@pytest.mark.parametrize("policy,block_policy", [("manual", "manual"), ("default", "manual"),
                         ("legacy", "manual"), ("reconcile", "manual")])
def test_retry_safe_handler_cannot_override_pinned_policy(clean_case, policy, block_policy):
    case = clean_case
    configure_recovery(case, 0, policy)
    handler = attach_retry_registry(case, key=case.workflow.steps[0].handler, retry_safe=True)
    attempt = prepare_running(case, phase="during_step")
    case.session.scalar.side_effect = [case.state, case.now]
    finalise_blocked_and_verify(case, attempt, 0, source_run=case.runs[-1], policy=block_policy)
    case.session.add.assert_not_called()
    handler.assert_not_called()


def test_reconcile_policy_with_retry_capacity_still_requires_reconciliation(clean_case):
    case = clean_case
    definition = case.workflow.model_dump(mode="json", exclude_none=True)
    definition["steps"][0]["recovery"] = {"policy": "reconcile", "max_retries": 4,
                                           "retry_delay_seconds": 15}
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.definitions.all.return_value = [(case.workflow_id, definition)]
    handler = attach_retry_registry(case, key=case.workflow.steps[0].handler, retry_safe=True)
    attempt = prepare_running(case, phase="during_step")
    case.session.scalar.side_effect = [case.state, case.now]
    finalise_blocked_and_verify(case, attempt, 0, source_run=case.runs[-1], policy="manual")
    handler.assert_not_called()
    case.session.add.assert_not_called()


def test_step_retry_preserves_completed_prefix_from_earlier_attempt(clean_case):
    case = clean_case
    configure_step_retry(case, 1)
    handler = attach_retry_registry(case, key=case.workflow.steps[1].handler, retry_safe=True)
    job(case)["status"] = "running"
    previous = add_attempt(case, status="failed", attempt_no=1)
    completed = add_run(case, previous, status="completed", outcome="valid")
    attempt = add_attempt(case, attempt_no=2)
    source = add_run(case, attempt, index=1)
    route(case, "recovery_required", 1)
    case.state.data["outputs"]["existing_output"] = str(uuid4())
    successor = add_successor(case)
    action = assert_recovery_schedule(case, attempt, index=1, used=1, delay=15, source_run=source)
    assert action.source_job_attempt_id == attempt.id
    assert action.source_step_run_id == source.id
    assert job(case)["steps"][0]["step_run_id"] == str(completed.id)
    assert completed.status == "completed"
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"
    handler.assert_not_called()


def test_duplicate_step_retry_notification_does_not_reschedule(clean_case):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case)
    action = assert_recovery_schedule(case, attempt, index=0, used=0, delay=15, source_run=source)
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block.id == action.execution_block_id
    reset_inspection(case)
    reject_running(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")
    case.session.scalar.assert_not_called()
    handler.assert_not_called()


@pytest.mark.parametrize("problem,message", [("renewed", "active_lease"),
                         ("stale_version", "State version mismatch"),
                         ("wrong_attempt", "Recovery JobAttempt mismatch"),
                         ("wrong_lineage", "quarantine_required"),
                         ("closed_ticket", "quarantine_required"),
                         ("existing_block", "execution_blocked")])
def test_step_retry_requires_fresh_locked_inspection(clean_case, problem, message):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case)
    stale = assess(case, "expired_attempt_with_running_step")
    reset_inspection(case)
    args = dict(ticket_id=stale.ticket_id, job_attempt_id=stale.job_attempt_id,
                expected_state_version=stale.state_version)
    if problem == "renewed":
        attempt.lease_expires_at = case.now + timedelta(seconds=60)
    elif problem == "stale_version":
        case.state.version += 1
    elif problem == "wrong_attempt":
        args["job_attempt_id"] = uuid4()
    elif problem == "wrong_lineage":
        source.operation_key = "unrelated"
    elif problem == "closed_ticket":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    else:
        case.ticket.execution_block = ExecutionBlock(id=uuid4(), created_at=case.now,
            error=ErrorData(code="invalid_state", message="Existing guard.")).model_dump(mode="json")
        case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_running(case, args, ValueError, message)
    assert all("COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" not in sql(call.args[0])
               for call in case.session.scalar.call_args_list)
    handler.assert_not_called()


@pytest.mark.parametrize("used", [-1, True, 1.5, None])
def test_step_retry_invalid_count_rejected_before_writes(clean_case, used):
    case = clean_case
    attempt, _, handler = prepare_step_retry(case)
    case.session.scalar.side_effect = [case.state, case.now, used]
    error, message = (LookupError, "Job not found") if used is None else (
        RuntimeError, "Invalid authorised recovery action count",
    )
    reject_running(case, finalisation_arguments(case, attempt), error, message)
    handler.assert_not_called()


def test_step_retry_budget_database_error_propagates(clean_case):
    case = clean_case
    attempt, _, handler = prepare_step_retry(case)
    error = OperationalError("SELECT", {}, RuntimeError("count unavailable"))
    case.session.scalar.side_effect = [case.state, case.now, error]
    reject_running(case, finalisation_arguments(case, attempt), OperationalError, "count unavailable")
    handler.assert_not_called()


def test_step_retry_invalid_schedule_rejected_before_writes(clean_case):
    case = clean_case
    attempt, _, handler = prepare_step_retry(case, delay=10**15)
    case.session.scalar.side_effect = [case.state, case.now, 0]
    reject_running(case, finalisation_arguments(case, attempt), OverflowError, None)
    handler.assert_not_called()


@pytest.mark.parametrize("failure", ["missing_block", "duplicate_action", "wrong_source", "second_flush"])
def test_step_retry_scheduling_failure_requires_whole_transaction_rollback(clean_case, failure):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case, index=1)
    before_state, before_prefix = deepcopy(vars(case.state)), snapshot(case.runs[:-1])
    stored_block = schedule_reads(case, attempt, 0)
    if failure == "missing_block":
        stored_block.one_or_none.side_effect = None
        stored_block.one_or_none.return_value = (case.ticket, False)
        error_type, message = ValueError, "execution block has changed"
    elif failure == "duplicate_action":
        case.session.scalar.side_effect = [case.state, case.now, 0, Mock()]
        error_type, message = ValueError, "already exists for execution block"
    elif failure == "wrong_source":
        case.session.scalar.side_effect = [case.state, case.now, 0, None, None]
        error_type, message = ValueError, "source execution reference"
    else:
        case.session.flush.side_effect = [None, RuntimeError("injected schedule flush failure")]
        error_type, message = RuntimeError, "injected schedule flush failure"
    with pytest.raises(error_type, match=message):
        running_operation(case)(**finalisation_arguments(case, attempt))
    assert case.session.flush.call_count == (2 if failure == "second_flush" else 1)
    assert attempt.status == source.status == "failed"
    assert vars(case.state) == before_state and snapshot(case.runs[:-1]) == before_prefix
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    if failure != "second_flush":
        case.session.add.assert_not_called()
    handler.assert_not_called()


def test_step_retry_first_flush_failure_never_inserts_action(clean_case):
    case = clean_case
    attempt, source, handler = prepare_step_retry(case)
    schedule_reads(case, attempt, 0)
    case.session.flush.side_effect = RuntimeError("injected source flush failure")
    with pytest.raises(RuntimeError, match="injected source flush failure"):
        running_operation(case)(**finalisation_arguments(case, attempt))
    assert attempt.status == source.status == "failed"
    case.session.add.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    handler.assert_not_called()


def test_service_rejects_invalid_handler_registry(clean_case):
    with pytest.raises(TypeError, match="handler_registry must be HandlerRegistry"):
        JobRecoveryService(clean_case.session, clean_case.route, handler_registry={})
    assert_no_writes(clean_case)


# Reconciliation scheduling uses the same durable write path as the other
# recovery kinds. Registration and budget are gates, not proof of an effect.


def configure_reconciliation(case, index, *, max_retries=0, retry_delay=0):
    definition = case.workflow.model_dump(mode="json", exclude_none=True)
    definition["steps"][index].update(
        handler="test_reconciled_handler",
        recovery={"policy": "reconcile", "max_retries": max_retries,
                  "retry_delay_seconds": retry_delay},
    )
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.definitions.all.return_value = [(case.workflow_id, definition)]


def attach_reconciliation_registry(case, *, key, enabled=True, retry_safe=False,
                                   budget_config=None):
    registry = HandlerRegistry()
    handler = Mock(side_effect=AssertionError("Scheduling must not execute the normal handler"))
    probe = Mock(side_effect=AssertionError("Scheduling must not execute the reconciliation handler"))
    registry.register(key, handler, retry_safe=retry_safe,
                      reconciliation_handler=probe if enabled else None)
    case.service = JobRecoveryService(case.session, case.route,
                                      handler_registry=registry, budget_config=budget_config)
    return handler, probe


def prepare_reconciliation(case, *, index=1, remaining=-1, budget_config=None,
                           max_retries=0, retry_delay=0):
    configure_reconciliation(case, index, max_retries=max_retries, retry_delay=retry_delay)
    handler, probe = attach_reconciliation_registry(
        case, key=case.workflow.steps[index].handler, budget_config=budget_config,
    )
    attempt = prepare_running(case, remaining=remaining,
                              phase="during_step" if index == 0 else "during_second_step")
    return attempt, case.runs[-1], handler, probe


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("remaining", [-1, 0], ids=["expired", "exact_expiry"])
@pytest.mark.parametrize("used", [0, 2], ids=["unused", "last_available"])
def test_schedule_reconciliation(clean_case, index, remaining, used):
    case = clean_case
    attempt, source, handler, probe = prepare_reconciliation(case, index=index, remaining=remaining)
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    action = assert_recovery_schedule(case, attempt, index=index, used=used, delay=30,
                                      source_run=source, kind="reconciliation")
    assert action.source_step_run_id == source.id
    assert action.source_job_attempt_id == attempt.id
    assert action.authorised_at is action.cancelled_at is None
    assert action.target_job_attempt_id is action.target_step_run_id is None
    assert attempt.status == source.status == "failed"
    assert job(case)["status"] == job(case)["steps"][index]["status"] == "running"
    assert job(case)["steps"][index]["step_run_id"] == str(source.id)
    assert case.route.call_count == 1
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("delay", [0, 1, 90])
def test_reconciliation_uses_independent_worker_limit_and_delay(clean_case, delay):
    case = clean_case
    config = RecoveryBudgetConfig(reconciliation_max_attempts=5,
                                  reconciliation_delay_seconds=delay,
                                  claim_max_retries=0)
    # A separate, nonzero execution retry budget must not be consulted.
    attempt, source, handler, probe = prepare_reconciliation(
        case, budget_config=config, max_retries=1, retry_delay=45,
    )
    action = assert_recovery_schedule(case, attempt, index=1, used=4, delay=delay,
                                      source_run=source, kind="reconciliation")
    assert action.not_before == case.now + timedelta(seconds=delay)
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("maximum,used", [(0, 0), (3, 3), (2, 5)])
def test_reconciliation_exhausted_or_disabled_leaves_manual_block(clean_case, maximum, used):
    case = clean_case
    attempt, source, handler, probe = prepare_reconciliation(
        case, budget_config=RecoveryBudgetConfig(reconciliation_max_attempts=maximum),
        max_retries=4, retry_delay=15,
    )
    case.session.scalar.side_effect = [case.state, case.now, used]
    finalise_blocked_and_verify(case, attempt, 1, source_run=source, step_budget_counted=True)
    count_query = case.session.scalar.call_args_list[-1].args[0]
    assert set(count_query.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, "reconciliation", source.step_key,
    }
    assert case.ticket.execution_block["policy"] == "manual"
    case.session.add.assert_not_called()
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("registration", ["missing_registry", "unknown_handler", "normal_only", "step_key_only"])
def test_reconcile_policy_requires_registered_probe(clean_case, registration):
    case = clean_case
    configure_reconciliation(case, 1)
    handlers = ()
    if registration != "missing_registry":
        key = {"unknown_handler": "unrelated_handler",
               "normal_only": case.workflow.steps[1].handler,
               "step_key_only": case.workflow.steps[1].key}[registration]
        handlers = attach_reconciliation_registry(case, key=key,
                                                  enabled=registration != "normal_only",
                                                  retry_safe=True)
    attempt = prepare_running(case, phase="during_second_step")
    case.session.scalar.side_effect = [case.state, case.now]
    finalise_blocked_and_verify(case, attempt, 1, source_run=case.runs[-1])
    assert case.ticket.execution_block["policy"] == "manual"
    case.session.add.assert_not_called()
    for handler in handlers:
        handler.assert_not_called()


@pytest.mark.parametrize("policy", ["manual", "default", "legacy", "retry"])
def test_reconciliation_capability_cannot_override_pinned_policy(clean_case, policy):
    case = clean_case
    configure_recovery(case, 0, policy)
    handler, probe = attach_reconciliation_registry(case, key=case.workflow.steps[0].handler)
    attempt = prepare_running(case, phase="during_step")
    case.session.scalar.side_effect = [case.state, case.now]
    finalise_blocked_and_verify(case, attempt, 0, source_run=case.runs[-1])
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("policy,kind,delay", [("retry", "step_retry", 15),
                                              ("reconcile", "reconciliation", 30)])
def test_both_capabilities_still_select_only_the_pinned_route(clean_case, policy, kind, delay):
    case = clean_case
    configure_recovery(case, 0, policy)
    handler, probe = attach_reconciliation_registry(case, key=case.workflow.steps[0].handler,
                                                    retry_safe=True)
    attempt = prepare_running(case, phase="during_step")
    action = assert_recovery_schedule(case, attempt, index=0, used=0, delay=delay,
                                      source_run=case.runs[-1], kind=kind)
    assert action.kind == kind
    handler.assert_not_called()
    probe.assert_not_called()


def test_reconciliation_preserves_completed_prefix_and_idle_successor(clean_case):
    case = clean_case
    configure_reconciliation(case, 1)
    handler, probe = attach_reconciliation_registry(case, key=case.workflow.steps[1].handler)
    job(case)["status"] = "running"
    previous = add_attempt(case, status="failed", attempt_no=1)
    completed = add_run(case, previous, status="completed", outcome="valid")
    attempt = add_attempt(case, attempt_no=2)
    source = add_run(case, attempt, index=1)
    route(case, "recovery_required", 1)
    case.state.data["outputs"]["existing_output"] = str(uuid4())
    successor = add_successor(case)
    action = assert_recovery_schedule(case, attempt, index=1, used=1, delay=30,
                                      source_run=source, kind="reconciliation")
    assert action.source_job_attempt_id == attempt.id
    assert job(case)["steps"][0]["step_run_id"] == str(completed.id)
    assert completed.status == "completed"
    assert case.state.data["jobs"][1]["id"] == str(successor)
    assert case.state.data["jobs"][1]["status"] == "idle"
    handler.assert_not_called()
    probe.assert_not_called()


def test_duplicate_reconciliation_notification_does_not_reschedule(clean_case):
    case = clean_case
    attempt, source, handler, probe = prepare_reconciliation(case)
    action = assert_recovery_schedule(case, attempt, index=1, used=0, delay=30,
                                      source_run=source, kind="reconciliation")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block.id == action.execution_block_id
    assert finding.block.policy == "reconcile"
    reset_inspection(case)
    reject_running(case, finalisation_arguments(case, attempt), ValueError, "execution_blocked")
    case.session.scalar.assert_not_called()
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("problem,message", [("renewed", "active_lease"),
                                             ("stale_version", "State version mismatch"),
                                             ("wrong_attempt", "Recovery JobAttempt mismatch"),
                                             ("wrong_lineage", "quarantine_required"),
                                             ("closed_ticket", "quarantine_required"),
                                             ("existing_block", "execution_blocked")])
def test_reconciliation_requires_fresh_locked_inspection(clean_case, problem, message):
    case = clean_case
    attempt, source, handler, probe = prepare_reconciliation(case)
    stale = assess(case, "expired_attempt_with_running_step")
    reset_inspection(case)
    args = dict(ticket_id=stale.ticket_id, job_attempt_id=stale.job_attempt_id,
                expected_state_version=stale.state_version)
    if problem == "renewed":
        attempt.lease_expires_at = case.now + timedelta(seconds=60)
    elif problem == "stale_version":
        case.state.version += 1
    elif problem == "wrong_attempt":
        args["job_attempt_id"] = uuid4()
    elif problem == "wrong_lineage":
        source.operation_key = "unrelated"
    elif problem == "closed_ticket":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    else:
        # Existing holds, including legacy reconcile blocks, are not promoted.
        case.ticket.execution_block = ExecutionBlock(
            job_id=case.job_id, step_key=source.step_key, source_step_run_id=source.id,
            policy="reconcile", created_at=case.now,
            error=ErrorData(code="lease_expired", message="Existing guard."),
        ).model_dump(mode="json", exclude_none=True)
        case.block_read.one_or_none.return_value = (case.ticket, True)
    reject_running(case, args, ValueError, message)
    assert all("COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" not in sql(call.args[0])
               for call in case.session.scalar.call_args_list)
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("used", [-1, True, 1.5, None])
def test_reconciliation_invalid_count_rejected_before_writes(clean_case, used):
    case = clean_case
    attempt, _, handler, probe = prepare_reconciliation(case)
    case.session.scalar.side_effect = [case.state, case.now, used]
    error, message = (LookupError, "Job not found") if used is None else (
        RuntimeError, "Invalid authorised recovery action count",
    )
    reject_running(case, finalisation_arguments(case, attempt), error, message)
    handler.assert_not_called()
    probe.assert_not_called()


def test_reconciliation_budget_database_error_propagates(clean_case):
    case = clean_case
    attempt, _, handler, probe = prepare_reconciliation(case)
    error = OperationalError("SELECT", {}, RuntimeError("count unavailable"))
    case.session.scalar.side_effect = [case.state, case.now, error]
    reject_running(case, finalisation_arguments(case, attempt), OperationalError, "count unavailable")
    handler.assert_not_called()
    probe.assert_not_called()


def test_reconciliation_invalid_schedule_rejected_before_writes(clean_case):
    case = clean_case
    attempt, _, handler, probe = prepare_reconciliation(
        case, budget_config=RecoveryBudgetConfig(reconciliation_delay_seconds=10**15),
    )
    case.session.scalar.side_effect = [case.state, case.now, 0]
    reject_running(case, finalisation_arguments(case, attempt), OverflowError, None)
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("failure", ["missing_block", "duplicate_action", "wrong_source", "first_flush", "second_flush"])
def test_reconciliation_scheduling_failure_requires_whole_transaction_rollback(clean_case, failure):
    case = clean_case
    attempt, source, handler, probe = prepare_reconciliation(case)
    before_state, before_prefix = deepcopy(vars(case.state)), snapshot(case.runs[:-1])
    stored_block = schedule_reads(case, attempt, 0)
    if failure == "missing_block":
        stored_block.one_or_none.side_effect = None
        stored_block.one_or_none.return_value = (case.ticket, False)
        error_type, message = ValueError, "execution block has changed"
    elif failure == "duplicate_action":
        case.session.scalar.side_effect = [case.state, case.now, 0, Mock()]
        error_type, message = ValueError, "already exists for execution block"
    elif failure == "wrong_source":
        case.session.scalar.side_effect = [case.state, case.now, 0, None, None]
        error_type, message = ValueError, "source execution reference"
    elif failure == "first_flush":
        case.session.flush.side_effect = RuntimeError("injected source flush failure")
        error_type, message = RuntimeError, "injected source flush failure"
    else:
        case.session.flush.side_effect = [None, RuntimeError("injected schedule flush failure")]
        error_type, message = RuntimeError, "injected schedule flush failure"
    with pytest.raises(error_type, match=message):
        running_operation(case)(**finalisation_arguments(case, attempt))
    assert case.session.flush.call_count == (2 if failure == "second_flush" else 1)
    # The mock cannot roll back flushed writes. A caller must roll back the
    # whole transaction, including the block and both execution closures.
    assert attempt.status == source.status == "failed"
    assert vars(case.state) == before_state and snapshot(case.runs[:-1]) == before_prefix
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    if failure != "second_flush":
        case.session.add.assert_not_called()
    handler.assert_not_called()
    probe.assert_not_called()


# Authorised Job reclaim. The same caller transaction keeps the Ticket lock
# through the attempt insertion, action authorisation and exact block clear.
# Mocked Sessions verify ordering, not PostgreSQL rollback/serialization.


def prepare_authorised_reclaim(case, *, index=1, later=False, used=0, overdue=0):
    source = prepare_running(case, phase="before_step" if index == 0 else "between_steps")
    source.status = "failed"
    source.ended_at = case.now
    source.error_json = {"code": "lease_expired", "message": "Execution lease has expired."}
    if later:
        source.attempt_no = 2
        prior = add_attempt(case, status="failed", attempt_no=1)
        prior.started_at = source.started_at - timedelta(minutes=5)
        prior.ended_at = source.started_at - timedelta(seconds=1)
        prior.lease_expires_at = prior.ended_at
        if index:
            completed = case.runs[0]
            completed.job_attempt_id = prior.id
            completed.started_at = prior.started_at + timedelta(seconds=1)
            completed.ended_at = prior.ended_at
    block = ExecutionBlock(
        id=uuid4(), job_id=case.job_id, step_key=case.workflow.steps[index].key,
        policy="retry", error=ErrorData.model_validate(source.error_json), created_at=case.now,
    )
    pending = RecoveryActionData(
        id=uuid4(), kind="job_reclaim", job_id=case.job_id, step_key=block.step_key,
        source_job_attempt_id=source.id, execution_block_id=block.id,
        created_at=case.now, not_before=case.now + timedelta(seconds=15),
    )
    case.ticket.execution_block = block.model_dump(mode="json")
    case.block_read.one_or_none.return_value = (case.ticket, True)
    case.action = RecoveryAction(**pending.model_dump(mode="python"))
    case.source = source
    case.block = block
    case.pending = pending
    case.now = pending.not_before + timedelta(seconds=overdue)
    case.lease_start = case.now + timedelta(seconds=1)
    case.authorised_at = case.lease_start + timedelta(microseconds=100)
    case.args = dict(ticket_id=case.ticket_id, action_id=pending.id, execution_block_id=block.id,
                     job_attempt_id=uuid4(), lease_token=uuid4(), worker_id="recovery-worker",
                     expected_state_version=case.state.version, lease_duration_seconds=60)
    authorisation_reads(case, used=used)
    return case


def authorisation_reads(case, *, used=0):
    reset_inspection(case)
    case.session.execute.side_effect = [case.block_read, case.plan, case.definitions,
                                        case.block_read, case.block_read]
    case.session.scalar.side_effect = [case.action, case.state, case.now, used,
                                       case.lease_start, case.action,
                                       case.args["job_attempt_id"], case.authorised_at]


def reject_job_reclaim(case, exception, message):
    before_action = snapshot([case.action])
    before_block = deepcopy(case.ticket.execution_block)
    reject_finalisation(case, case.args, exception, message,
                        operation=case.service.authorise_job_reclaim)
    assert snapshot([case.action]) == before_action
    assert case.ticket.execution_block == before_block


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("overdue", [0, 30])
def test_authorise_job_reclaim(clean_case, index, later, overdue):
    case = prepare_authorised_reclaim(clean_case, index=index, later=later, overdue=overdue, used=2)
    before_state = deepcopy(vars(case.state))
    before_runs, before_attempts = snapshot(case.runs), snapshot(case.attempts)
    if index:
        case.state.data["outputs"]["existing_output"] = str(uuid4())
        before_state = deepcopy(vars(case.state))
    before_block = deepcopy(case.ticket.execution_block)
    expected_action = case.pending.model_copy(update={
        "authorised_at": case.authorised_at, "target_job_attempt_id": case.args["job_attempt_id"],
    })

    def verify_flush():
        case.session.add.assert_called_once()
        new_attempt = case.session.add.call_args.args[0]
        assert isinstance(new_attempt, JobAttempt)
        assert new_attempt.status == "running" and new_attempt.purpose == "execution"
        assert new_attempt.id == case.args["job_attempt_id"]
        assert new_attempt.job_id == case.job_id
        assert new_attempt.attempt_no == case.source.attempt_no + 1
        assert new_attempt.started_at == case.lease_start
        assert new_attempt.lease_expires_at == case.lease_start + timedelta(seconds=60)
        assert new_attempt.lease_token == case.args["lease_token"]
        assert new_attempt.worker_id == case.args["worker_id"]
        assert new_attempt.ended_at is None and new_attempt.error_json is None
        flush_number = case.session.flush.call_count
        assert case.ticket.execution_block == (None if flush_number == 3 else before_block)
        saved = RecoveryActionData.model_validate(case.action, from_attributes=True)
        assert saved == (case.pending if flush_number == 1 else expected_action)
        assert snapshot(case.runs) == before_runs and snapshot(case.attempts) == before_attempts
        assert vars(case.state) == before_state

    case.session.flush.side_effect = verify_flush
    claim = case.service.authorise_job_reclaim(**case.args)
    assert claim == ClaimedJobAttempt(
        case.args["job_attempt_id"], case.job_id, case.source.attempt_no + 1,
        case.args["lease_token"], case.lease_start + timedelta(seconds=60),
        case.state.version, StateData.model_validate(case.state.data),
    )
    assert case.session.flush.call_count == 3
    verify_flush()
    for method in ("add_all", "delete", "begin", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [name for name, _ in reads] == [
        "execute", "scalar", "scalar", "execute", "execute", "scalars", "scalars",
        "scalar", "scalar", "scalar", "execute", "scalar", "scalar", "scalar", "execute",
    ]
    assert "FOR UPDATE" in sql(reads[0][1])
    assert "NEATJOY.RECOVERY_ACTIONS" in sql(reads[1][1])
    assert "NEATJOY.JOBS.TICKET_ID =" in sql(reads[1][1])
    assert "FOR UPDATE" in sql(reads[2][1])
    assert "FOR UPDATE OF JOB_ATTEMPTS" in sql(reads[5][1]).replace("NEATJOY.", "")
    assert "FOR UPDATE OF STEP_RUNS" in sql(reads[6][1]).replace("NEATJOY.", "")
    params = reads[6][1].compile(dialect=postgresql.dialect()).params.values()
    assert any(isinstance(value, (set, list)) and case.source.id in value for value in params)
    count = reads[8][1]
    assert "AUTHORISED_AT IS NOT NULL" in sql(count)
    assert "RECOVERY_ACTIONS.STEP_KEY =" not in sql(count)
    assert set(count.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, "job_reclaim",
    }
    assert all("CLOCK_TIMESTAMP()" in sql(reads[i][1]) for i in (7, 9, 13))
    assert "FOR UPDATE OF RECOVERY_ACTIONS" in sql(reads[11][1]).replace("NEATJOY.", "")
    assert "FOR UPDATE" in sql(reads[14][1])
    assert case.route.call_count == 1


@pytest.mark.parametrize("field", ["ticket_id", "action_id", "execution_block_id", "job_attempt_id", "lease_token"])
def test_reclaim_authorisation_requires_uuid(clean_case, field):
    case = prepare_authorised_reclaim(clean_case)
    case.args[field] = str(case.args[field])
    reject_job_reclaim(case, TypeError, field)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("field,value", [("lease_duration_seconds", 0), ("lease_duration_seconds", True),
                                         ("lease_duration_seconds", "60"), ("expected_state_version", 0),
                                         ("expected_state_version", False), ("worker_id", " "),
                                         ("worker_id", "x" * 151)])
def test_reclaim_authorisation_validates_claim_request(clean_case, field, value):
    case = prepare_authorised_reclaim(clean_case)
    case.args[field] = value
    reject_job_reclaim(case, ValueError, field)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem", ["transaction", "new", "dirty", "deleted"])
def test_reclaim_authorisation_requires_clean_transaction(clean_case, problem):
    case = prepare_authorised_reclaim(clean_case)
    if problem == "transaction":
        case.session.in_transaction.return_value = False
        message = "active transaction"
    else:
        setattr(case.session, problem, {object()})
        message = "clean Session"
    reject_job_reclaim(case, RuntimeError, message)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,exception,message", [
    ("missing_ticket", LookupError, "Ticket not found"),
    ("unblocked", ValueError, "does not permit Job reclaim"),
    ("manual", ValueError, "does not permit Job reclaim"),
    ("stale_block", ValueError, "does not permit Job reclaim"),
    ("running_source", ValueError, "does not permit Job reclaim"),
    ("wrong_error", ValueError, "does not permit Job reclaim"),
    ("malformed", ValueError, "Field required"),
    ("missing_action", LookupError, "RecoveryAction not found"),
    ("wrong_kind", ValueError, "not a Job reclaim"),
    ("cancelled", ValueError, "not pending"),
    ("authorised", ValueError, "not pending"),
    ("wrong_generation", ValueError, "does not match execution block"),
    ("wrong_job", ValueError, "does not match execution block"),
    ("wrong_step", ValueError, "does not match execution block"),
    ("before_block", ValueError, "does not match execution block"),
])
def test_reclaim_authorisation_requires_matching_pending_action(clean_case, problem, exception, message):
    case = prepare_authorised_reclaim(clean_case)
    if problem == "missing_ticket":
        case.block_read.one_or_none.return_value = None
    elif problem == "unblocked":
        case.block_read.one_or_none.return_value = (case.ticket, False)
    elif problem == "manual":
        case.ticket.execution_block["policy"] = "manual"
    elif problem == "stale_block":
        case.args["execution_block_id"] = uuid4()
    elif problem == "running_source":
        case.ticket.execution_block["source_step_run_id"] = str(uuid4())
    elif problem == "wrong_error":
        case.ticket.execution_block["error"]["code"] = "invalid_state"
    elif problem == "malformed":
        case.ticket.execution_block = {}
    elif problem == "missing_action":
        case.session.scalar.side_effect = [None]
    elif problem == "wrong_kind":
        case.action.kind = "step_retry"
        case.action.source_step_run_id = uuid4()
    elif problem == "cancelled":
        case.action.cancelled_at = case.now
    elif problem == "authorised":
        case.action.authorised_at = case.now
        case.action.target_job_attempt_id = uuid4()
    elif problem == "wrong_generation":
        case.action.execution_block_id = uuid4()
    elif problem == "wrong_job":
        case.action.job_id = uuid4()
    elif problem == "wrong_step":
        case.action.step_key = "unrelated"
    else:
        case.action.created_at = case.block.created_at - timedelta(seconds=1)
    reject_job_reclaim(case, exception, message)
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("stale_version", "State version mismatch"), ("missing_state", "quarantine_required"),
    ("invalid_state", "quarantine_required"), ("wrong_plan", "quarantine_required"),
    ("invalid_workflow", "quarantine_required"), ("closed", "Ticket is not in_progress"),
    ("running_step", "eligible idle Step"), ("wrong_step", "eligible idle Step"),
    ("idle_job", "Idle Job has existing attempt history"),
])
def test_reclaim_authorisation_revalidates_state_and_pinned_routing(clean_case, problem, message):
    case = prepare_authorised_reclaim(clean_case)
    if problem == "stale_version":
        case.state.version += 1
    elif problem == "missing_state":
        case.session.scalar.side_effect = [case.action, None]
    elif problem == "invalid_state":
        case.state.data = {}
    elif problem == "wrong_plan":
        case.plan.all.return_value = [(case.job_id, uuid4())]
    elif problem == "invalid_workflow":
        case.definitions.all.return_value = []
    elif problem == "closed":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    elif problem == "running_step":
        job(case)["steps"][1].update(status="running", step_run_id=str(uuid4()))
        route(case, "recovery_required", 1)
    elif problem == "wrong_step":
        # Keep routing valid for a fresh idle next Step, but change the
        # schedule/block together to a different Step key.
        case.action.step_key = "unrelated"
        case.ticket.execution_block["step_key"] = "unrelated"
    else:
        case = prepare_idle_reclaim_state(case)
    reject_job_reclaim(case, ValueError, message)


def prepare_idle_reclaim_state(case):
    # Make the Job's entire logical progress untouched, while retaining ended
    # execution history and the stale schedule for the first Step.
    job(case)["status"] = "idle"
    for step in job(case)["steps"]:
        step.update(status="idle", step_run_id=None, outcome=None)
    case.action.step_key = case.workflow.steps[0].key
    case.ticket.execution_block["step_key"] = case.action.step_key
    route(case, "ready", 0)
    return case


@pytest.mark.parametrize("problem,message", [
    ("missing_source", "Source JobAttempt does not belong"),
    ("later_attempt", "valid latest source JobAttempt"),
    ("duplicate_number", "valid latest source JobAttempt"),
    ("invalid_number", "valid latest source JobAttempt"),
    ("number_overflow", "valid latest source JobAttempt"),
    ("wrong_purpose", "does not match the expired boundary block"),
    ("wrong_status", "does not match the expired boundary block"),
    ("wrong_end", "does not match the expired boundary block"),
    ("wrong_error", "does not match the expired boundary block"),
    ("active_lease", "does not match the expired boundary block"),
    ("missing_expiry", "does not match the expired boundary block"),
    ("old_id", "fresh attempt ID and lease token"),
    ("old_token", "fresh attempt ID and lease token"),
    ("live_attempt", "unfinished JobAttempt"),
    ("orphan_run", "no running owner"),
    ("wrong_operation", "Selected StepRun lineage"),
    ("missing_run", "Selected StepRun lineage"),
    ("idle_history", "inconsistent historical StepRun lineage"),
    ("extra_source_run", "non-completed or unselected"),
    ("wrong_run_time", "inconsistent historical StepRun lineage"),
    ("overlapping_attempts", "attempt history times are inconsistent"),
])
def test_reclaim_authorisation_rejects_inconsistent_history(clean_case, problem, message):
    case = prepare_authorised_reclaim(clean_case)
    source = case.source
    if problem == "missing_source":
        case.action.source_job_attempt_id = uuid4()
    elif problem in ("later_attempt", "duplicate_number"):
        add_attempt(case, status="failed", attempt_no=2 if problem == "later_attempt" else 1)
    elif problem in ("invalid_number", "number_overflow"):
        source.attempt_no = 0 if problem == "invalid_number" else 2_147_483_647
    elif problem == "wrong_purpose":
        source.purpose = "reconciliation"
    elif problem == "wrong_status":
        source.status = "completed"
    elif problem == "wrong_end":
        source.ended_at -= timedelta(seconds=1)
    elif problem == "wrong_error":
        source.error_json = {"code": "handler_error", "message": "Different failure."}
    elif problem in ("active_lease", "missing_expiry"):
        source.lease_expires_at = case.now if problem == "active_lease" else None
    elif problem == "old_id":
        case.args["job_attempt_id"] = source.id
    elif problem == "old_token":
        case.args["lease_token"] = source.lease_token
    elif problem == "live_attempt":
        add_attempt(case, attempt_no=2)
    elif problem == "orphan_run":
        add_run(case, source, index=1, select_run=False)
    elif problem == "wrong_operation":
        case.runs[0].operation_key = "unrelated"
    elif problem == "missing_run":
        case.runs.clear()
    elif problem == "idle_history":
        run = add_run(case, source, index=1, status="failed", select_run=False)
        run.started_at = source.started_at
        run.ended_at = source.ended_at
    elif problem == "extra_source_run":
        run = add_run(case, source, status="completed", outcome="valid", select_run=False)
        run.started_at = source.started_at
        run.ended_at = source.ended_at
    elif problem == "wrong_run_time":
        case.runs[0].ended_at = source.ended_at + timedelta(seconds=1)
    elif problem == "overlapping_attempts":
        source.attempt_no = 2
        add_attempt(case, status="failed", attempt_no=1)
    reject_job_reclaim(case, ValueError, message)


@pytest.mark.parametrize("used,exception,message", [(3, ValueError, "budget is exhausted"),
    (5, ValueError, "budget is exhausted"), (-1, RuntimeError, "Invalid authorised"),
    (True, RuntimeError, "Invalid authorised"), (None, LookupError, "Job not found")])
def test_reclaim_authorisation_rechecks_budget(clean_case, used, exception, message):
    case = prepare_authorised_reclaim(clean_case, used=used)
    reject_job_reclaim(case, exception, message)


def test_reclaim_authorisation_respects_disabled_budget(clean_case):
    case = prepare_authorised_reclaim(clean_case)
    case.service = JobRecoveryService(case.session, case.route,
                                     budget_config=RecoveryBudgetConfig(claim_max_retries=0))
    reject_job_reclaim(case, ValueError, "budget is exhausted")


def test_reclaim_authorisation_rejects_before_due_time(clean_case):
    case = prepare_authorised_reclaim(clean_case, overdue=-1)
    reject_job_reclaim(case, ValueError, "not due")
    assert all("COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" not in sql(call.args[0])
               for call in case.session.scalar.call_args_list)


def test_reclaim_authorisation_rejects_clock_regression_before_claim(clean_case):
    case = prepare_authorised_reclaim(clean_case)
    case.lease_start = case.now - timedelta(seconds=1)
    authorisation_reads(case)
    reject_job_reclaim(case, ValueError, "not due")


@pytest.mark.parametrize("failure", [1, 2, 3])
def test_reclaim_authorisation_flush_failure_requires_full_rollback(clean_case, failure):
    case = prepare_authorised_reclaim(clean_case)
    before_state = deepcopy(vars(case.state))
    before_attempts, before_runs = snapshot(case.attempts), snapshot(case.runs)
    case.session.flush.side_effect = [None] * (failure - 1) + [RuntimeError("injected flush failure")]
    with pytest.raises(RuntimeError, match="injected flush failure"):
        case.service.authorise_job_reclaim(**case.args)
    assert case.session.flush.call_count == failure
    assert vars(case.state) == before_state
    assert snapshot(case.attempts) == before_attempts and snapshot(case.runs) == before_runs
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    if failure == 1:
        assert case.action.authorised_at is None
    if failure < 3:
        assert case.ticket.execution_block == case.block.model_dump(mode="json")


@pytest.mark.parametrize("problem,message", [("expired", "lease is not valid"),
                                               ("regressed", "lease is not valid"),
                                               ("target_missing", "target execution reference"),
                                               ("changed_action", "changed during Job reclaim"),
                                               ("changed_block", "execution block has changed")])
def test_reclaim_authorisation_rejects_late_conflicts(clean_case, problem, message):
    case = prepare_authorised_reclaim(clean_case)
    if problem == "expired":
        case.authorised_at = case.lease_start + timedelta(seconds=60)
        authorisation_reads(case)
    elif problem == "regressed":
        case.authorised_at = case.now
        authorisation_reads(case)
    elif problem == "target_missing":
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, case.action, None]
    elif problem == "changed_action":
        changed = RecoveryAction(**case.pending.model_copy(update={"source_job_attempt_id": uuid4()}).model_dump(mode="python"))
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, changed, case.args["job_attempt_id"],
                                           case.authorised_at]
    else:
        # Simulate an unexpected changed diagnostic in the last locked read.
        def mutate_at_second_flush():
            if case.session.flush.call_count == 2:
                case.ticket.execution_block["error"]["message"] = "Changed"
        case.session.flush.side_effect = mutate_at_second_flush
    with pytest.raises(ValueError, match=message):
        case.service.authorise_job_reclaim(**case.args)
    assert case.ticket.execution_block is not None
    assert case.session.flush.call_count == (1 if problem == "target_missing" else 2)
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def test_duplicate_reclaim_authorisation_cannot_claim_again(clean_case):
    case = prepare_authorised_reclaim(clean_case)
    case.service.authorise_job_reclaim(**case.args)
    case.block_read.one_or_none.return_value = (case.ticket, False)
    authorisation_reads(case)
    reject_job_reclaim(case, ValueError, "does not permit Job reclaim")
    case.session.scalar.assert_not_called()


def test_reclaim_rejects_unselected_idle_step_run_from_earlier_attempt(clean_case):
    case = prepare_authorised_reclaim(clean_case, later=True)
    previous = next(attempt for attempt in case.attempts if attempt.id != case.source.id)
    run = add_run(case, previous, index=1, status="failed", select_run=False)
    run.started_at = previous.started_at
    run.ended_at = previous.ended_at
    reject_job_reclaim(case, ValueError, "inconsistent historical StepRun lineage")
    query = case.session.scalars.call_args_list[-1].args[0]
    # The full-history inclusion set includes both ended attempts.
    assert any(isinstance(value, (set, list)) and {previous.id, case.source.id} <= set(value)
               for value in query.compile(dialect=postgresql.dialect()).params.values())


def test_reclaim_rejects_reused_lease_token_from_previous_attempt(clean_case):
    case = prepare_authorised_reclaim(clean_case, later=True)
    previous = next(attempt for attempt in case.attempts if attempt.id != case.source.id)
    case.args["lease_token"] = previous.lease_token
    reject_job_reclaim(case, ValueError, "fresh attempt ID and lease token")


def test_reclaim_preserves_untouched_successor(clean_case):
    case = prepare_authorised_reclaim(clean_case)
    successor_id = add_successor(case)
    before = deepcopy(vars(case.state))
    result = case.service.authorise_job_reclaim(**case.args)
    assert vars(case.state) == before
    assert result.state_data.jobs[-1].id == successor_id
    assert result.state_data.jobs[-1].status == "idle"


def test_reclaim_budget_query_error_leaves_schedule_pending(clean_case):
    case = prepare_authorised_reclaim(clean_case, used=OperationalError(
        "SELECT", {}, RuntimeError("count unavailable"),
    ))
    reject_job_reclaim(case, OperationalError, "count unavailable")


# Stage 8B. A pending Step retry is not a claim. Exercise actual repository
# writes and lock/read ordering with mock Sessions; no external effects.


def prepare_authorised_retry(case, *, index=0, used=0, overdue=0, limit=2, prior_retry=False):
    attempt, source, handler = prepare_step_retry(case, index=index, limit=limit)
    if index:
        # A genuine sequential prefix must finish before the interrupted Step.
        case.runs[0].started_at = source.started_at - timedelta(seconds=20)
        case.runs[0].ended_at = source.started_at - timedelta(seconds=1)
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    if prior_retry:
        attempt.attempt_no = 2
        earlier = add_attempt(case, status="failed", attempt_no=1)
        earlier.started_at = attempt.started_at - timedelta(minutes=5)
        earlier.ended_at = attempt.started_at - timedelta(seconds=1)
        earlier.lease_expires_at = earlier.ended_at
        earlier.error_json = {"code": "lease_expired", "message": "Execution lease has expired."}
        earlier_run = add_run(case, earlier, index=index, status="failed", select_run=False)
        earlier_run.started_at = earlier.started_at + timedelta(seconds=1)
        earlier_run.ended_at = earlier.ended_at
        earlier_run.error_json = deepcopy(earlier.error_json)
        if index:
            prefix = case.runs[0]
            prefix.job_attempt_id = earlier.id
            prefix.started_at = earlier.started_at
            prefix.ended_at = earlier_run.started_at
    # Use the real Stage 7B scheduling path to build a valid recovery hold.
    pending = assert_recovery_schedule(case, attempt, index=index, used=int(prior_retry),
                                      delay=15, source_run=source)
    case.block = ExecutionBlock.model_validate(case.ticket.execution_block)
    case.pending = pending
    case.action = RecoveryAction(**pending.model_dump(mode="python"))
    case.source = attempt
    case.source_run = source
    case.handler = handler
    case.block_read.one_or_none.return_value = (case.ticket, True)
    case.now = pending.not_before + timedelta(seconds=overdue)
    case.lease_start = case.now + timedelta(seconds=1)
    case.authorised_at = case.lease_start + timedelta(microseconds=100)
    case.args = dict(ticket_id=case.ticket_id, action_id=pending.id, execution_block_id=case.block.id,
                     job_attempt_id=uuid4(), step_run_id=uuid4(), lease_token=uuid4(),
                     worker_id="retry-worker", expected_state_version=case.state.version,
                     lease_duration_seconds=60)
    case.session.flush.side_effect = None
    authorisation_reads(case, used=used)
    return case


def reject_step_retry(case, exception, message):
    before_action = snapshot([case.action])
    reject_finalisation(case, case.args, exception, message, operation=case.service.authorise_step_retry)
    assert snapshot([case.action]) == before_action
    case.handler.assert_not_called()


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("prior_retry", [False, True])
@pytest.mark.parametrize("overdue", [0, 30])
def test_authorise_step_retry(clean_case, index, prior_retry, overdue):
    case = prepare_authorised_retry(clean_case, index=index, prior_retry=prior_retry,
                                    used=int(prior_retry), overdue=overdue)
    before = deepcopy(vars(case.state))
    old_attempts, old_runs = snapshot(case.attempts), snapshot(case.runs)
    old_block = deepcopy(case.ticket.execution_block)
    expected_data = StateData.model_validate(before["data"]).model_dump(mode="json")
    expected_data["jobs"][0]["steps"][index]["step_run_id"] = str(case.args["step_run_id"])
    expected = StateData.model_validate(expected_data)
    expected_action = case.pending.model_copy(update={
        "authorised_at": case.authorised_at, "target_job_attempt_id": case.args["job_attempt_id"],
        "target_step_run_id": case.args["step_run_id"],
    })

    def verify_flush():
        number = case.session.flush.call_count
        new_attempt = case.session.add.call_args_list[0].args[0]
        assert isinstance(new_attempt, JobAttempt)
        assert new_attempt.id == case.args["job_attempt_id"] and new_attempt.job_id == case.job_id
        assert new_attempt.attempt_no == case.source.attempt_no + 1
        assert new_attempt.status == "running" and new_attempt.purpose == "execution"
        assert new_attempt.lease_token == case.args["lease_token"]
        assert new_attempt.worker_id == case.args["worker_id"]
        assert new_attempt.started_at == case.lease_start
        assert new_attempt.lease_expires_at == case.lease_start + timedelta(seconds=60)
        assert new_attempt.ended_at is None and new_attempt.error_json is None
        if number == 1:
            case.session.add.assert_called_once()
            assert vars(case.state) == before
        else:
            assert case.session.add.call_count == 2
            target = case.session.add.call_args_list[1].args[0]
            assert isinstance(target, StepRun)
            assert target.id == case.args["step_run_id"]
            assert target.job_attempt_id == new_attempt.id
            assert target.step_key == case.source_run.step_key
            assert target.operation_key == case.source_run.operation_key
            assert target.started_at == new_attempt.started_at
            assert target.status == "running"
            assert target.outcome is target.ended_at is target.error_json is None
            assert case.state.version == before["version"] + 1
            assert StateData.model_validate(case.state.data) == expected
        assert snapshot(case.attempts) == old_attempts and snapshot(case.runs) == old_runs
        assert case.ticket.execution_block == (None if number == 4 else old_block)
        assert RecoveryActionData.model_validate(case.action, from_attributes=True) == (
            expected_action if number >= 3 else case.pending
        )

    case.session.flush.side_effect = verify_flush
    claim = case.service.authorise_step_retry(**case.args)
    assert claim == ClaimedJobAttempt(
        case.args["job_attempt_id"], case.job_id, case.source.attempt_no + 1,
        case.args["lease_token"], case.lease_start + timedelta(seconds=60),
        before["version"] + 1, expected,
    )
    assert case.session.flush.call_count == 4
    verify_flush()
    for method in ("add_all", "delete", "begin", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [name for name, _ in reads] == [
        "execute", "scalar", "scalar", "execute", "execute", "scalars", "scalars",
        "scalar", "scalar", "scalar", "execute", "scalar", "scalar", "scalar", "execute",
    ]
    assert "FOR UPDATE" in sql(reads[0][1]) and "FOR UPDATE" in sql(reads[2][1])
    assert "FOR UPDATE OF JOB_ATTEMPTS" in sql(reads[5][1]).replace("NEATJOY.", "")
    assert "FOR UPDATE OF STEP_RUNS" in sql(reads[6][1]).replace("NEATJOY.", "")
    assert "FOR UPDATE OF RECOVERY_ACTIONS" in sql(reads[11][1]).replace("NEATJOY.", "")
    assert all("CLOCK_TIMESTAMP()" in sql(reads[i][1]) for i in (7, 9, 13))
    count = reads[8][1]
    assert "AUTHORISED_AT IS NOT NULL" in sql(count)
    assert "RECOVERY_ACTIONS.STEP_KEY =" in sql(count)
    assert set(count.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, "step_retry", case.source_run.step_key,
    }
    target_query = reads[12][1]
    assert "NEATJOY.STEP_RUNS.JOB_ATTEMPT_ID = NEATJOY.JOB_ATTEMPTS.ID" in sql(target_query)
    assert set(target_query.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, case.args["job_attempt_id"],
        case.args["step_run_id"], case.source_run.step_key,
    }
    case.route.assert_called_once()
    case.handler.assert_not_called()


@pytest.mark.parametrize("field", ["ticket_id", "action_id", "execution_block_id", "job_attempt_id", "step_run_id", "lease_token"])
def test_retry_authorisation_requires_uuid(clean_case, field):
    case = prepare_authorised_retry(clean_case)
    case.args[field] = str(case.args[field])
    reject_step_retry(case, TypeError, field)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,message", [("transaction", "active transaction"), ("new", "clean Session"),
    ("dirty", "clean Session"), ("deleted", "clean Session")])
def test_retry_authorisation_requires_clean_transaction(clean_case, problem, message):
    case = prepare_authorised_retry(clean_case)
    if problem == "transaction":
        case.session.in_transaction.return_value = False
    else:
        setattr(case.session, problem, {object()})
    reject_step_retry(case, RuntimeError, message)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("missing_block", "does not permit Step retry"), ("manual", "does not permit Step retry"),
    ("reconcile", "does not permit Step retry"), ("boundary", "does not permit Step retry"),
    ("stale_generation", "does not permit Step retry"), ("wrong_error", "does not permit Step retry"),
    ("wrong_kind", "not a Step retry"), ("wrong_job", "does not match execution block"),
    ("wrong_step", "does not match execution block"), ("wrong_source", "does not match execution block"),
    ("wrong_action_generation", "does not match execution block"), ("cancelled", "not pending"),
    ("authorised", "not pending"),
])
def test_retry_authorisation_requires_exact_pending_action(clean_case, problem, message):
    case = prepare_authorised_retry(clean_case)
    if problem == "missing_block":
        case.block_read.one_or_none.return_value = (case.ticket, False)
    elif problem in ("manual", "reconcile"):
        case.ticket.execution_block["policy"] = problem
    elif problem == "boundary":
        case.ticket.execution_block["source_step_run_id"] = None
    elif problem == "stale_generation":
        case.args["execution_block_id"] = uuid4()
    elif problem == "wrong_error":
        case.ticket.execution_block["error"]["code"] = "external_result_unknown"
    elif problem == "wrong_kind":
        case.action.kind = "reconciliation"
    elif problem in ("wrong_job", "wrong_source", "wrong_action_generation"):
        setattr(case.action, {"wrong_job": "job_id", "wrong_source": "source_step_run_id",
                             "wrong_action_generation": "execution_block_id"}[problem], uuid4())
    elif problem == "wrong_step":
        case.action.step_key = "unrelated"
    elif problem == "cancelled":
        case.action.cancelled_at = case.now
    else:
        case.action.authorised_at = case.now
        case.action.target_job_attempt_id = uuid4()
        case.action.target_step_run_id = uuid4()
    reject_step_retry(case, ValueError, message)
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("policy", ["manual", "reconcile", "legacy", "default"])
def test_retry_authorisation_rechecks_pinned_policy(clean_case, policy):
    case = prepare_authorised_retry(clean_case)
    configure_recovery(case, 0, policy)
    route(case, "recovery_required", 0)
    reject_step_retry(case, ValueError, "Pinned recovery policy")
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("capability", ["absent_registry", "absent_handler", "unsafe", "step_key_only"])
def test_retry_authorisation_rechecks_handler_capability(clean_case, capability):
    case = prepare_authorised_retry(clean_case)
    registry = None if capability == "absent_registry" else HandlerRegistry()
    if capability in ("unsafe", "step_key_only"):
        registry.register(case.workflow.steps[0].handler if capability == "unsafe" else case.workflow.steps[0].key,
                          case.handler, retry_safe=capability != "unsafe")
    case.service = JobRecoveryService(case.session, case.route, handler_registry=registry)
    reject_step_retry(case, ValueError, "registered retry-safe handler")
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("problem,message", [("version", "State version mismatch"),
    ("closed", "Ticket is not in_progress"), ("wrong_plan", "quarantine_required"),
    ("missing_workflow", "quarantine_required"), ("idle_step", "eligible interrupted Step"),
    ("changed_selection", "selected running Step"), ("wrong_step", "eligible interrupted Step")])
def test_retry_authorisation_rechecks_state(clean_case, problem, message):
    case = prepare_authorised_retry(clean_case)
    if problem == "version":
        case.state.version += 1
    elif problem == "closed":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    elif problem == "wrong_plan":
        case.plan.all.return_value = [(case.job_id, uuid4())]
    elif problem == "missing_workflow":
        case.definitions.all.return_value = []
    elif problem == "idle_step":
        job(case)["steps"][0].update(status="idle", step_run_id=None)
        route(case, "ready", 0)
    elif problem == "changed_selection":
        job(case)["steps"][0]["step_run_id"] = str(uuid4())
    else:
        case.action.step_key = case.ticket.execution_block["step_key"] = "unrelated"
    reject_step_retry(case, ValueError, message)


@pytest.mark.parametrize("problem,message", [
    ("missing_source", "Source JobAttempt does not belong"),
    ("later_attempt", "valid latest source JobAttempt"),
    ("source_purpose", "expired Step block"), ("wrong_attempt_error", "expired Step block"),
    ("source_unexpired", "expired Step block"), ("source_end", "expired Step block"),
    ("live_attempt", "unfinished JobAttempt"), ("missing_run", "Selected StepRun lineage"),
    ("run_completed", "Selected StepRun lineage"), ("wrong_operation", "Selected StepRun lineage"),
    ("wrong_owner", "expired Step block"), ("wrong_run_error", "expired Step block"),
    ("wrong_run_end", "expired Step block"), ("started_after_expiry", "expired Step block"),
    ("old_id", "fresh attempt ID"), ("old_token", "fresh attempt ID"),
    ("old_run_id", "fresh StepRun ID"), ("prefix_id", "fresh StepRun ID"),
    ("extra_source_run", "conflicting history"), ("unknown_step_history", "historical StepRun lineage"),
    ("prefix_overlap", "prefix overlaps"), ("orphan", "no running owner"),
])
def test_retry_authorisation_rejects_invalid_source_history(clean_case, problem, message):
    case = prepare_authorised_retry(clean_case, index=1)
    attempt, source = case.source, case.source_run
    if problem == "missing_source":
        case.action.source_job_attempt_id = uuid4()
    elif problem == "later_attempt":
        add_attempt(case, status="failed", attempt_no=2)
    elif problem == "source_purpose":
        attempt.purpose = "reconciliation"
    elif problem == "wrong_attempt_error":
        attempt.error_json = {"code": "handler_error", "message": "Other error."}
    elif problem == "source_unexpired":
        attempt.lease_expires_at = case.now
    elif problem == "source_end":
        attempt.ended_at -= timedelta(seconds=1)
    elif problem == "live_attempt":
        add_attempt(case, attempt_no=2)
    elif problem == "missing_run":
        case.runs.remove(source)
    elif problem == "run_completed":
        source.status = "completed"
    elif problem == "wrong_operation":
        source.operation_key = "wrong"
    elif problem == "wrong_owner":
        previous = add_attempt(case, status="failed", attempt_no=1)
        attempt.attempt_no = 2
        previous.started_at = attempt.started_at - timedelta(minutes=5)
        previous.ended_at = attempt.started_at - timedelta(seconds=1)
        previous.lease_expires_at = previous.ended_at
        source.job_attempt_id = previous.id
        source.started_at = previous.started_at
        source.ended_at = previous.ended_at
    elif problem == "wrong_run_error":
        source.error_json = None
    elif problem == "wrong_run_end":
        source.ended_at -= timedelta(seconds=1)
    elif problem == "started_after_expiry":
        source.started_at = attempt.lease_expires_at
    elif problem == "old_id":
        case.args["job_attempt_id"] = attempt.id
    elif problem == "old_token":
        case.args["lease_token"] = attempt.lease_token
    elif problem == "old_run_id":
        case.args["step_run_id"] = source.id
    elif problem == "prefix_id":
        case.args["step_run_id"] = case.runs[0].id
    elif problem == "extra_source_run":
        run = add_run(case, attempt, index=1, status="failed", select_run=False)
        run.started_at = attempt.started_at
        run.ended_at = attempt.ended_at
    elif problem == "unknown_step_history":
        # Unknown historical Step keys cannot establish a safe boundary.
        run = add_run(case, attempt, index=0, status="failed", select_run=False)
        run.step_key = "unrelated"
        run.operation_key = f"{case.job_id}:unrelated"
        run.started_at = attempt.started_at
        run.ended_at = attempt.ended_at
    elif problem == "prefix_overlap":
        case.runs[0].ended_at = source.started_at + timedelta(seconds=1)
    else:
        add_run(case, attempt, index=0, select_run=False)
    reject_step_retry(case, ValueError, message)


def test_retry_rejects_prior_completed_result_for_same_step(clean_case):
    case = prepare_authorised_retry(clean_case, prior_retry=True, used=1)
    earlier = next(run for run in case.runs if run.id != case.source_run.id)
    earlier.status = "completed"
    earlier.error_json = None
    reject_step_retry(case, ValueError, "conflicting history")


def test_retry_rejects_ended_unselected_idle_step_history(clean_case):
    case = prepare_authorised_retry(clean_case, prior_retry=True, used=1)
    owner = next(attempt for attempt in case.attempts if attempt.id != case.source.id)
    extra = add_run(case, owner, index=1, status="failed", select_run=False)
    extra.started_at, extra.ended_at = owner.started_at, owner.ended_at
    reject_step_retry(case, ValueError, "historical StepRun lineage")


@pytest.mark.parametrize("used,exception,message", [(2, ValueError, "budget is exhausted"),
    (5, ValueError, "budget is exhausted"), (-1, RuntimeError, "Invalid authorised"),
    (True, RuntimeError, "Invalid authorised"), (None, LookupError, "Job not found")])
def test_retry_authorisation_rechecks_budget(clean_case, used, exception, message):
    case = prepare_authorised_retry(clean_case, used=used)
    reject_step_retry(case, exception, message)


def test_retry_authorisation_checks_due_time_before_writes(clean_case):
    case = prepare_authorised_retry(clean_case, overdue=-1)
    reject_step_retry(case, ValueError, "not due")
    assert all("COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" not in sql(call.args[0])
               for call in case.session.scalar.call_args_list)


def test_retry_authorisation_checks_fresh_clock_before_claim(clean_case):
    case = prepare_authorised_retry(clean_case)
    case.lease_start = case.now - timedelta(seconds=1)
    authorisation_reads(case)
    reject_step_retry(case, ValueError, "not due")


@pytest.mark.parametrize("failure", [1, 2, 3, 4])
def test_retry_authorisation_flush_failures_require_full_rollback(clean_case, failure):
    case = prepare_authorised_retry(clean_case, index=1)
    old_attempts, old_runs = snapshot(case.attempts), snapshot(case.runs)
    old_state = deepcopy(vars(case.state))
    case.session.flush.side_effect = [None] * (failure - 1) + [RuntimeError("injected flush failure")]
    with pytest.raises(RuntimeError, match="injected flush failure"):
        case.service.authorise_step_retry(**case.args)
    assert case.session.flush.call_count == failure
    assert case.session.add.call_count == (1 if failure == 1 else 2)
    assert snapshot(case.attempts) == old_attempts and snapshot(case.runs) == old_runs
    if failure == 1:
        assert vars(case.state) == old_state
    if failure < 3:
        assert case.action.authorised_at is None
    if failure < 4:
        assert case.ticket.execution_block == case.block.model_dump(mode="json")
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    case.handler.assert_not_called()


@pytest.mark.parametrize("problem,message", [("expired", "lease is not valid"),
    ("regressed", "lease is not valid"), ("missing_target", "target execution reference"),
    ("changed_action", "changed during Step retry"), ("changed_block", "execution block has changed")])
def test_retry_authorisation_rejects_late_conflicts(clean_case, problem, message):
    case = prepare_authorised_retry(clean_case)
    if problem in ("expired", "regressed"):
        case.authorised_at = (case.lease_start + timedelta(seconds=60) if problem == "expired" else case.now)
        authorisation_reads(case)
    elif problem == "missing_target":
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, case.action, None]
    elif problem == "changed_action":
        changed = RecoveryAction(**case.pending.model_copy(update={"source_job_attempt_id": uuid4()}).model_dump(mode="python"))
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, changed, case.args["job_attempt_id"], case.authorised_at]
    else:
        def mutate_block():
            if case.session.flush.call_count == 3:
                case.ticket.execution_block["error"]["message"] = "Changed"
        case.session.flush.side_effect = mutate_block
    with pytest.raises(ValueError, match=message):
        case.service.authorise_step_retry(**case.args)
    assert case.ticket.execution_block is not None
    assert case.session.flush.call_count == (2 if problem == "missing_target" else 3)
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    case.handler.assert_not_called()


def test_retry_duplicate_notification_cannot_authorise_again(clean_case):
    case = prepare_authorised_retry(clean_case)
    case.service.authorise_step_retry(**case.args)
    case.block_read.one_or_none.return_value = (case.ticket, False)
    authorisation_reads(case)
    reject_step_retry(case, ValueError, "does not permit Step retry")
    case.session.scalar.assert_not_called()


def test_retry_can_be_inspected_as_normal_execution_after_commit(clean_case):
    case = prepare_authorised_retry(clean_case, index=1)
    claim = case.service.authorise_step_retry(**case.args)
    case.attempts.append(case.session.add.call_args_list[0].args[0])
    case.runs.append(case.session.add.call_args_list[1].args[0])
    case.block_read.one_or_none.return_value = (case.ticket, False)
    case.now = case.authorised_at
    reset_inspection(case)
    assert assess(case, "active_lease").job_attempt_id == claim.job_attempt_id
    case.now = claim.lease_expires_at
    reset_inspection(case)
    finding = assess(case, "expired_attempt_with_running_step")
    assert finding.job_attempt_id == claim.job_attempt_id
    assert finding.source_step_run_id == case.args["step_run_id"]
    case.handler.assert_not_called()


# Stage 8C: first reconciliation authorisation. The source remains selected
# and the block stays present; probe ownership is not normal execution.


def prepare_authorised_reconciliation(case, *, index=1, later=False, used=0,
                                      overdue=0, budget_config=None):
    attempt, source, handler, probe = prepare_reconciliation(
        case, index=index, budget_config=budget_config,
    )
    if index:
        prefix = case.runs[0]
        prefix.started_at = source.started_at - timedelta(seconds=20)
        prefix.ended_at = source.started_at - timedelta(seconds=1)
        case.state.data["outputs"]["existing_output"] = str(uuid4())
    if later:
        attempt.attempt_no = 2
        prior = add_attempt(case, status="failed", attempt_no=1)
        prior.started_at = attempt.started_at - timedelta(minutes=5)
        prior.ended_at = attempt.started_at - timedelta(seconds=1)
        prior.lease_expires_at = prior.ended_at
        prior.error_json = {"code": "lease_expired", "message": "Execution lease has expired."}
        if index:
            prefix.job_attempt_id = prior.id
            prefix.started_at = prior.started_at + timedelta(seconds=1)
            prefix.ended_at = prior.ended_at
    # Exercise the actual scheduling path. Its authorised budget was still
    # available when the schedule was created; it can change before claiming.
    delay = (budget_config or RecoveryBudgetConfig()).reconciliation_delay_seconds
    pending = assert_recovery_schedule(case, attempt, index=index, used=0,
                                       delay=delay, source_run=source, kind="reconciliation")
    case.block = ExecutionBlock.model_validate(case.ticket.execution_block)
    case.pending = pending
    case.action = RecoveryAction(**pending.model_dump(mode="python"))
    case.source, case.source_run, case.handler, case.probe = attempt, source, handler, probe
    case.block_read.one_or_none.return_value = (case.ticket, True)
    case.now = pending.not_before + timedelta(seconds=overdue)
    case.lease_start = case.now + timedelta(seconds=1)
    case.authorised_at = case.lease_start + timedelta(microseconds=100)
    case.args = dict(ticket_id=case.ticket_id, action_id=pending.id,
                     execution_block_id=case.block.id, job_attempt_id=uuid4(),
                     step_run_id=uuid4(), lease_token=uuid4(), worker_id="probe-worker",
                     expected_state_version=case.state.version, lease_duration_seconds=60)
    case.session.flush.side_effect = None
    authorisation_reads(case, used=used)
    return case


def assert_no_probe_calls(case):
    case.handler.assert_not_called()
    case.probe.assert_not_called()


def reject_reconciliation_authorisation(case, exception, message):
    before_action = snapshot([case.action])
    reject_finalisation(case, case.args, exception, message,
                        operation=case.service.authorise_reconciliation)
    assert snapshot([case.action]) == before_action
    assert_no_probe_calls(case)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("overdue", [0, 30])
def test_authorise_reconciliation_preserves_state_and_block(clean_case, index, later, overdue):
    case = prepare_authorised_reconciliation(clean_case, index=index, later=later,
                                              overdue=overdue, used=2)
    before_state = deepcopy(vars(case.state))
    before_attempts, before_runs = snapshot(case.attempts), snapshot(case.runs)
    before_block = deepcopy(case.ticket.execution_block)
    expected_action = case.pending.model_copy(update={
        "authorised_at": case.authorised_at, "target_job_attempt_id": case.args["job_attempt_id"],
        "target_step_run_id": case.args["step_run_id"],
    })

    def verify_flush():
        number = case.session.flush.call_count
        assert vars(case.state) == before_state
        assert case.ticket.execution_block == before_block
        assert snapshot(case.attempts) == before_attempts
        assert snapshot(case.runs) == before_runs
        assert case.session.add.call_count == (1 if number == 1 else 2)
        new_attempt = case.session.add.call_args_list[0].args[0]
        assert isinstance(new_attempt, JobAttempt)
        assert new_attempt.id == case.args["job_attempt_id"] and new_attempt.job_id == case.job_id
        assert new_attempt.purpose == "reconciliation" and new_attempt.status == "running"
        assert new_attempt.attempt_no == case.source.attempt_no + 1
        assert new_attempt.started_at == case.lease_start
        assert new_attempt.lease_token == case.args["lease_token"]
        assert new_attempt.worker_id == case.args["worker_id"]
        assert new_attempt.lease_expires_at == case.lease_start + timedelta(seconds=60)
        assert new_attempt.ended_at is new_attempt.error_json is None
        if number >= 2:
            probe_run = case.session.add.call_args_list[1].args[0]
            assert isinstance(probe_run, StepRun)
            assert probe_run.id == case.args["step_run_id"] != case.source_run.id
            assert probe_run.job_attempt_id == new_attempt.id
            assert probe_run.operation_key == case.source_run.operation_key
            assert probe_run.step_key == case.source_run.step_key
            assert probe_run.started_at == new_attempt.started_at
            assert probe_run.status == "running"
            assert probe_run.ended_at is probe_run.outcome is probe_run.error_json is None
        saved = RecoveryActionData.model_validate(case.action, from_attributes=True)
        assert saved == (expected_action if number == 3 else case.pending)

    case.session.flush.side_effect = verify_flush
    claim = case.service.authorise_reconciliation(**case.args)
    assert claim == ClaimedJobAttempt(
        case.args["job_attempt_id"], case.job_id, case.source.attempt_no + 1,
        case.args["lease_token"], case.lease_start + timedelta(seconds=60),
        case.state.version, StateData.model_validate(case.state.data), purpose="reconciliation",
    )
    assert claim.state_data.jobs[0].steps[index].step_run_id == case.source_run.id
    assert case.session.flush.call_count == 3
    verify_flush()
    for method in ("add_all", "delete", "begin", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [name for name, _ in reads] == [
        "execute", "scalar", "scalar", "execute", "execute", "scalars", "scalars",
        "scalar", "scalar", "scalar", "execute", "scalar", "scalar", "scalar", "execute",
    ]
    assert all("FOR UPDATE" in sql(reads[i][1]) for i in (0, 2, 5, 6, 10, 11, 14))
    assert "FOR UPDATE OF RECOVERY_ACTIONS" in sql(reads[11][1]).replace("NEATJOY.", "")
    count = reads[8][1]
    assert "AUTHORISED_AT IS NOT NULL" in sql(count)
    assert set(count.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, "reconciliation", case.source_run.step_key,
    }
    target_query = reads[12][1]
    assert "JOIN NEATJOY.STEP_RUNS" in sql(target_query)
    assert set(target_query.compile(dialect=postgresql.dialect()).params.values()) == {
        case.ticket_id, case.job_id, case.args["job_attempt_id"], case.args["step_run_id"],
        case.source_run.step_key,
    }
    assert all("CLOCK_TIMESTAMP()" in sql(reads[i][1]) for i in (7, 9, 13))
    case.route.assert_called_once()
    assert_no_probe_calls(case)


@pytest.mark.parametrize("field", ["ticket_id", "action_id", "execution_block_id", "job_attempt_id",
                                    "step_run_id", "lease_token"])
def test_reconciliation_authorisation_requires_uuid(clean_case, field):
    case = prepare_authorised_reconciliation(clean_case)
    case.args[field] = str(case.args[field])
    reject_reconciliation_authorisation(case, TypeError, field)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("transaction", "active transaction"), ("new", "clean Session"),
    ("dirty", "clean Session"), ("deleted", "clean Session"),
])
def test_reconciliation_authorisation_requires_clean_transaction(clean_case, problem, message):
    case = prepare_authorised_reconciliation(clean_case)
    if problem == "transaction":
        case.session.in_transaction.return_value = False
    else:
        setattr(case.session, problem, {object()})
    reject_reconciliation_authorisation(case, RuntimeError, message)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,exception,message", [
    ("missing_block", ValueError, "does not permit Reconciliation"),
    ("manual", ValueError, "does not permit Reconciliation"),
    ("retry", ValueError, "does not permit Reconciliation"),
    ("legacy", ValueError, "does not permit Reconciliation"),
    ("stale_generation", ValueError, "does not permit Reconciliation"),
    ("wrong_error", ValueError, "does not permit Reconciliation"),
    ("missing_action", LookupError, "RecoveryAction not found"),
    ("wrong_kind", ValueError, "not a Reconciliation"),
    ("wrong_job", ValueError, "does not match execution block"),
    ("wrong_source", ValueError, "does not match execution block"),
    ("wrong_step", ValueError, "does not match execution block"),
    ("wrong_action_generation", ValueError, "does not match execution block"),
    ("cancelled", ValueError, "not pending"),
    ("authorised", ValueError, "not pending"),
])
def test_reconciliation_authorisation_requires_exact_pending_action(clean_case, problem, exception, message):
    case = prepare_authorised_reconciliation(clean_case)
    if problem == "missing_block":
        case.block_read.one_or_none.return_value = (case.ticket, False)
    elif problem in ("manual", "retry"):
        case.ticket.execution_block["policy"] = problem
    elif problem == "legacy":
        case.ticket.execution_block.pop("id")
    elif problem == "stale_generation":
        case.args["execution_block_id"] = uuid4()
    elif problem == "wrong_error":
        case.ticket.execution_block["error"]["code"] = "external_result_unknown"
    elif problem == "missing_action":
        case.session.scalar.side_effect = [None]
    elif problem == "wrong_kind":
        case.action.kind = "step_retry"
    elif problem in ("wrong_job", "wrong_source", "wrong_action_generation"):
        setattr(case.action, {"wrong_job": "job_id", "wrong_source": "source_step_run_id",
                             "wrong_action_generation": "execution_block_id"}[problem], uuid4())
    elif problem == "wrong_step":
        case.action.step_key = "unrelated"
    elif problem == "cancelled":
        case.action.cancelled_at = case.now
    else:
        case.action.authorised_at = case.now
        case.action.target_job_attempt_id = uuid4()
        case.action.target_step_run_id = uuid4()
    reject_reconciliation_authorisation(case, exception, message)
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("policy", ["manual", "retry", "legacy", "default"])
def test_reconciliation_authorisation_rechecks_pinned_policy(clean_case, policy):
    case = prepare_authorised_reconciliation(clean_case, index=0)
    configure_recovery(case, 0, policy)
    route(case, "recovery_required", 0)
    reject_reconciliation_authorisation(case, ValueError, "Pinned recovery policy")
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("capability", ["absent_registry", "absent_handler", "normal_only", "step_key_only"])
def test_reconciliation_authorisation_rechecks_probe_capability(clean_case, capability):
    case = prepare_authorised_reconciliation(clean_case, index=0)
    registry = None if capability == "absent_registry" else HandlerRegistry()
    if capability in ("normal_only", "step_key_only"):
        registry.register(case.workflow.steps[0].handler if capability == "normal_only" else case.workflow.steps[0].key,
                          case.handler, retry_safe=True,
                          reconciliation_handler=case.probe if capability == "step_key_only" else None)
    case.service = JobRecoveryService(case.session, case.route, handler_registry=registry)
    reject_reconciliation_authorisation(case, ValueError, "registered reconciliation handler")
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("version", "State version mismatch"), ("closed", "Ticket is not in_progress"),
    ("wrong_plan", "quarantine_required"), ("missing_workflow", "quarantine_required"),
    ("idle_step", "eligible interrupted Step"), ("changed_selection", "selected running Step"),
    ("wrong_step", "eligible interrupted Step"),
])
def test_reconciliation_authorisation_revalidates_state(clean_case, problem, message):
    case = prepare_authorised_reconciliation(clean_case, index=0)
    if problem == "version":
        case.state.version += 1
    elif problem == "closed":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    elif problem == "wrong_plan":
        case.plan.all.return_value = [(case.job_id, uuid4())]
    elif problem == "missing_workflow":
        case.definitions.all.return_value = []
    elif problem == "idle_step":
        job(case)["steps"][0].update(status="idle", step_run_id=None)
        route(case, "ready", 0)
    elif problem == "changed_selection":
        job(case)["steps"][0]["step_run_id"] = str(uuid4())
    else:
        case.action.step_key = case.ticket.execution_block["step_key"] = "unrelated"
    reject_reconciliation_authorisation(case, ValueError, message)


@pytest.mark.parametrize("problem,message", [
    ("missing_source", "Source JobAttempt does not belong"),
    ("live_probe", "unfinished JobAttempt"),
    ("ended_probe", "valid latest source JobAttempt"),
    ("wrong_purpose", "expired Step block"),
    ("unexpired_source", "expired Step block"),
    ("missing_run", "Selected StepRun lineage"),
    ("completed_run", "Selected StepRun lineage"),
    ("wrong_operation", "Selected StepRun lineage"),
    ("wrong_diagnostic", "expired Step block"),
    ("wrong_end", "expired Step block"),
    ("old_id", "fresh attempt ID"), ("old_token", "fresh attempt ID"),
    ("old_run", "fresh StepRun ID"), ("prefix_id", "fresh StepRun ID"),
    ("prefix_overlap", "prefix overlaps"),
    ("extra_source_run", "conflicting history"),
])
def test_reconciliation_authorisation_rejects_invalid_source_history(clean_case, problem, message):
    case = prepare_authorised_reconciliation(clean_case)
    attempt, source = case.source, case.source_run
    if problem == "missing_source":
        case.action.source_job_attempt_id = uuid4()
    elif problem in ("live_probe", "ended_probe"):
        add_attempt(case, purpose="reconciliation", attempt_no=2,
                    status="running" if problem == "live_probe" else "failed")
    elif problem == "wrong_purpose":
        attempt.purpose = "reconciliation"
    elif problem == "unexpired_source":
        attempt.lease_expires_at = case.now
    elif problem == "missing_run":
        case.runs.remove(source)
    elif problem == "completed_run":
        source.status = "completed"
    elif problem == "wrong_operation":
        source.operation_key = "unrelated"
    elif problem == "wrong_diagnostic":
        source.error_json = None
    elif problem == "wrong_end":
        source.ended_at -= timedelta(seconds=1)
    elif problem == "old_id":
        case.args["job_attempt_id"] = attempt.id
    elif problem == "old_token":
        case.args["lease_token"] = attempt.lease_token
    elif problem == "old_run":
        case.args["step_run_id"] = source.id
    elif problem == "prefix_id":
        case.args["step_run_id"] = case.runs[0].id
    elif problem == "prefix_overlap":
        case.runs[0].ended_at = source.started_at + timedelta(seconds=1)
    else:
        run = add_run(case, attempt, index=1, status="failed", select_run=False)
        run.started_at, run.ended_at = attempt.started_at, attempt.ended_at
    reject_reconciliation_authorisation(case, ValueError, message)


def test_reconciliation_rejects_earlier_completed_result_for_interrupted_step(clean_case):
    case = prepare_authorised_reconciliation(clean_case, index=0, later=True)
    earlier = next(attempt for attempt in case.attempts if attempt.id != case.source.id)
    run = add_run(case, earlier, status="completed", outcome="valid", select_run=False)
    run.started_at, run.ended_at = earlier.started_at, earlier.ended_at
    reject_reconciliation_authorisation(case, ValueError, "conflicting history")


@pytest.mark.parametrize("used,exception,message", [
    (3, ValueError, "budget is exhausted"), (5, ValueError, "budget is exhausted"),
    (-1, RuntimeError, "Invalid authorised"), (True, RuntimeError, "Invalid authorised"),
    (None, LookupError, "Job not found"),
])
def test_reconciliation_authorisation_rechecks_budget(clean_case, used, exception, message):
    case = prepare_authorised_reconciliation(clean_case, used=used)
    reject_reconciliation_authorisation(case, exception, message)


def test_reconciliation_authorisation_rechecks_current_worker_limit(clean_case):
    case = prepare_authorised_reconciliation(clean_case)
    case.service = JobRecoveryService(case.session, case.route, handler_registry=case.service._handlers,
        budget_config=RecoveryBudgetConfig(reconciliation_max_attempts=0))
    reject_reconciliation_authorisation(case, ValueError, "budget is exhausted")


def test_reconciliation_uses_persisted_due_time_not_changed_delay(clean_case):
    case = prepare_authorised_reconciliation(clean_case, budget_config=RecoveryBudgetConfig(
        claim_max_retries=0, reconciliation_max_attempts=1, reconciliation_delay_seconds=0))
    case.service = JobRecoveryService(case.session, case.route, handler_registry=case.service._handlers,
        budget_config=RecoveryBudgetConfig(claim_max_retries=0, reconciliation_max_attempts=1,
                                           reconciliation_delay_seconds=600))
    claim = case.service.authorise_reconciliation(**case.args)
    assert claim.purpose == "reconciliation"
    assert case.action.authorised_at == case.authorised_at
    assert case.action.not_before == case.pending.not_before
    assert_no_probe_calls(case)


def test_reconciliation_authorisation_rejects_before_due_time(clean_case):
    case = prepare_authorised_reconciliation(clean_case, overdue=-1)
    reject_reconciliation_authorisation(case, ValueError, "not due")
    assert all("COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" not in sql(call.args[0])
               for call in case.session.scalar.call_args_list)


def test_reconciliation_authorisation_rechecks_clock_before_claim(clean_case):
    case = prepare_authorised_reconciliation(clean_case)
    case.lease_start = case.now - timedelta(seconds=1)
    authorisation_reads(case)
    reject_reconciliation_authorisation(case, ValueError, "not due")


@pytest.mark.parametrize("failure", [1, 2, 3])
def test_reconciliation_authorisation_flush_failures_require_full_rollback(clean_case, failure):
    case = prepare_authorised_reconciliation(clean_case)
    old_state, old_block = deepcopy(vars(case.state)), deepcopy(case.ticket.execution_block)
    old_attempts, old_runs = snapshot(case.attempts), snapshot(case.runs)
    case.session.flush.side_effect = [None] * (failure - 1) + [RuntimeError("injected flush failure")]
    with pytest.raises(RuntimeError, match="injected flush failure"):
        case.service.authorise_reconciliation(**case.args)
    assert case.session.flush.call_count == failure
    assert case.session.add.call_count == (1 if failure == 1 else 2)
    assert vars(case.state) == old_state and case.ticket.execution_block == old_block
    assert snapshot(case.attempts) == old_attempts and snapshot(case.runs) == old_runs
    if failure < 3:
        assert case.action.authorised_at is None
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    assert_no_probe_calls(case)


@pytest.mark.parametrize("problem,message", [
    ("expired", "lease is not valid"), ("regressed", "lease is not valid"),
    ("missing_target", "target execution reference"), ("changed_action", "changed during Reconciliation"),
    ("changed_block", "execution block has changed"), ("missing_block", "no execution block"),
])
def test_reconciliation_authorisation_rejects_late_conflicts(clean_case, problem, message):
    case = prepare_authorised_reconciliation(clean_case)
    old_state = deepcopy(vars(case.state))
    if problem in ("expired", "regressed"):
        case.authorised_at = (case.lease_start + timedelta(seconds=60) if problem == "expired" else case.now)
        authorisation_reads(case)
    elif problem == "missing_target":
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, case.action, None]
    elif problem == "changed_action":
        changed = RecoveryAction(**case.pending.model_copy(update={
            "source_job_attempt_id": uuid4(),
        }).model_dump(mode="python"))
        case.session.scalar.side_effect = [case.action, case.state, case.now, 0,
                                           case.lease_start, changed, case.args["job_attempt_id"], case.authorised_at]
    else:
        def mutate_block():
            if case.session.flush.call_count == 3:
                if problem == "changed_block":
                    case.ticket.execution_block["error"]["message"] = "Changed"
                else:
                    case.ticket.execution_block = None
                    case.block_read.one_or_none.return_value = (case.ticket, False)
        case.session.flush.side_effect = mutate_block
    with pytest.raises(ValueError, match=message):
        case.service.authorise_reconciliation(**case.args)
    assert vars(case.state) == old_state
    assert case.session.flush.call_count == (2 if problem == "missing_target" else 3)
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    assert_no_probe_calls(case)


def test_duplicate_reconciliation_authorisation_preserves_block_and_budget(clean_case):
    case = prepare_authorised_reconciliation(clean_case)
    case.service.authorise_reconciliation(**case.args)
    authorisation_reads(case)
    reject_reconciliation_authorisation(case, ValueError, "not pending")
    case.session.scalars.assert_not_called()
    assert case.ticket.execution_block == case.block.model_dump(mode="json")


def test_authorised_probe_remains_blocked_to_ordinary_assessment(clean_case):
    case = prepare_authorised_reconciliation(clean_case)
    claim = case.service.authorise_reconciliation(**case.args)
    case.attempts.append(case.session.add.call_args_list[0].args[0])
    case.runs.append(case.session.add.call_args_list[1].args[0])
    case.now = claim.lease_expires_at
    reset_inspection(case)
    finding = assess(case, "execution_blocked")
    assert finding.block == case.block
    assert finding.source_step_run_id == case.source_run.id
    case.session.scalars.assert_not_called()
    # If the block were incorrectly removed, normal assessment must not
    # interpret the reconciliation attempt as normal execution authority.
    case.ticket.execution_block = None
    case.block_read.one_or_none.return_value = (case.ticket, False)
    reset_inspection(case)
    quarantine(case, message="Reconciliation attempt has no execution block")
    assert_no_probe_calls(case)


# Stage 9A: a committed probe retains its exact block and source selection.
# Use real scheduling + authorisation code to create the mocked saved records.


def probe_ownership_reads(case, *, renew_at=None):
    reset_inspection(case)
    case.session.execute.side_effect = [case.block_read, case.block_read, case.plan, case.definitions]
    case.session.scalar.side_effect = [case.action, case.state, case.now]
    if renew_at is not None:
        case.session.scalar.side_effect = [case.action, case.state, case.now, renew_at]


def prepare_probe_ownership(case, *, index=1, later=False, elapsed=5):
    case = prepare_authorised_reconciliation(case, index=index, later=later)
    case.claim = case.service.authorise_reconciliation(**case.args)
    case.target_attempt = case.session.add.call_args_list[0].args[0]
    case.target_run = case.session.add.call_args_list[1].args[0]
    case.attempts.append(case.target_attempt)
    case.runs.append(case.target_run)
    case.now = case.lease_start + timedelta(seconds=elapsed)
    case.ownership_args = {key: value for key, value in case.args.items()
                           if key not in ("worker_id", "lease_duration_seconds")}
    case.ownership_args["job_id"] = case.job_id
    probe_ownership_reads(case)
    return case


def verify_probe(case):
    return case.service.verify_reconciliation_ownership(**case.ownership_args)


def renew_probe(case, duration=60):
    return case.service.renew_reconciliation_lease(
        **case.ownership_args, lease_duration_seconds=duration,
    )


def probe_snapshot(case):
    return (deepcopy(vars(case.state)), deepcopy(case.ticket.execution_block),
            snapshot(case.attempts), snapshot(case.runs), snapshot([case.action]))


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("later", [False, True])
def test_verify_committed_probe_ownership(clean_case, index, later):
    case = prepare_probe_ownership(clean_case, index=index, later=later)
    successor = add_successor(case)
    before = probe_snapshot(case)
    result = verify_probe(case)
    from schemas import ReconciliationOwnership
    assert isinstance(result, ReconciliationOwnership)
    assert result.action == RecoveryActionData.model_validate(case.action, from_attributes=True)
    assert result.action.target_step_run_id == case.target_run.id
    assert result.action.target_job_attempt_id == case.target_attempt.id
    assert result.action.source_step_run_id == case.source_run.id
    assert result.block == case.block
    assert result.step == case.workflow.steps[index]
    assert result.operation_key == case.source_run.operation_key == case.target_run.operation_key
    assert result.state_version == case.state.version
    assert result.state_data == StateData.model_validate(case.state.data)
    assert result.state_data.jobs[0].steps[index].step_run_id == case.source_run.id
    assert result.state_data.jobs[-1].id == successor
    assert result.lease_expires_at == case.claim.lease_expires_at
    assert probe_snapshot(case) == before
    assert_no_writes(case)
    assert_no_probe_calls(case)
    reads = [(call[0], call.args[0]) for call in case.session.mock_calls
             if call[0] in ("execute", "scalar", "scalars")]
    assert [name for name, _ in reads] == [
        "execute", "execute", "scalar", "scalar", "execute", "execute", "scalars", "scalars", "scalar",
    ]
    assert all("FOR UPDATE" in sql(reads[i][1]) for i in (0, 1, 3, 6, 7))
    assert "RECOVERY_ACTIONS" in sql(reads[2][1]) and "JOBS.TICKET_ID" in sql(reads[2][1])
    assert "CLOCK_TIMESTAMP()" in sql(reads[-1][1])
    assert all("COUNT(" not in sql(query) for _, query in reads)
    # Both the failed source and probe's owning attempts are included in
    # the complete-history query. No selected-run-only shortcut is used.
    params = reads[7][1].compile(dialect=postgresql.dialect()).params.values()
    assert any(isinstance(value, (list, set)) and {case.source.id, case.target_attempt.id} <= set(value)
               for value in params)


@pytest.mark.parametrize("remaining", [1, 30, 60, 120])
def test_reconciliation_heartbeat_only_extends_target_lease(clean_case, remaining):
    case = prepare_probe_ownership(clean_case)
    case.target_attempt.lease_expires_at = case.now + timedelta(seconds=remaining)
    # Budget is already consumed. A reduced limit cannot retroactively
    # count or cancel an already authorised heartbeat.
    case.service = JobRecoveryService(case.session, case.route,
        handler_registry=case.service._handlers,
        budget_config=RecoveryBudgetConfig(reconciliation_max_attempts=0))
    probe_ownership_reads(case, renew_at=case.now)
    expected = probe_snapshot(case)
    expiry = case.now + timedelta(seconds=max(60, remaining))
    next(row for row in expected[2] if row["id"] == case.target_attempt.id)["lease_expires_at"] = expiry
    assert renew_probe(case) == expiry
    assert probe_snapshot(case) == expected
    assert case.session.flush.call_count == int(remaining < 60)
    for method in ("add", "add_all", "delete", "begin", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()
    assert "CLOCK_TIMESTAMP()" in sql(case.session.scalar.call_args_list[-1].args[0])
    assert all("COUNT(" not in sql(call.args[0]) for call in case.session.scalar.call_args_list)
    assert_no_probe_calls(case)
    # A subsequent read sees the extended expiry, not the original claim.
    probe_ownership_reads(case)
    assert verify_probe(case).lease_expires_at == expiry
    assert_no_writes(case)


def test_repeated_reconciliation_renewal_uses_persisted_expiry(clean_case):
    case = prepare_probe_ownership(clean_case)
    for _ in range(3):
        before = case.target_attempt.lease_expires_at
        case.now += timedelta(seconds=10)
        probe_ownership_reads(case, renew_at=case.now + timedelta(microseconds=100))
        expiry = renew_probe(case)
        assert expiry > before
        assert case.target_attempt.lease_expires_at == expiry
        assert case.ticket.execution_block == case.block.model_dump(mode="json")
        assert case.state.version == case.claim.state_version
        assert case.action.authorised_at == case.authorised_at
        assert case.session.flush.call_count == 1
    assert_no_probe_calls(case)


def reject_probe_ownership(case, operation, exception, message):
    before = probe_snapshot(case)
    with pytest.raises(exception, match=message):
        (verify_probe if operation == "verify" else renew_probe)(case)
    assert probe_snapshot(case) == before
    assert_no_writes(case)
    assert_no_probe_calls(case)


@pytest.mark.parametrize("operation", ["verify", "renew"])
@pytest.mark.parametrize("field", ["ticket_id", "job_id", "action_id", "execution_block_id",
                                   "job_attempt_id", "step_run_id", "lease_token"])
def test_probe_ownership_requires_uuid_scope(clean_case, operation, field):
    case = prepare_probe_ownership(clean_case)
    case.ownership_args[field] = str(case.ownership_args[field])
    reject_probe_ownership(case, operation, TypeError, field)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("value", [None, 0, True, -1, "5"])
def test_probe_ownership_requires_version(clean_case, value):
    case = prepare_probe_ownership(clean_case)
    case.ownership_args["expected_state_version"] = value
    reject_probe_ownership(case, "verify", ValueError, "expected_state_version")
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("duration", [0, -1, True, 1.5, "60", None])
def test_probe_renewal_requires_positive_integer_duration(clean_case, duration):
    case = prepare_probe_ownership(clean_case)
    before = probe_snapshot(case)
    with pytest.raises(ValueError, match="lease_duration_seconds"):
        renew_probe(case, duration)
    assert probe_snapshot(case) == before
    case.session.execute.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("problem", ["no_transaction", "new", "dirty", "deleted"])
def test_probe_renewal_requires_clean_transaction(clean_case, problem):
    case = prepare_probe_ownership(clean_case)
    if problem == "no_transaction":
        case.session.in_transaction.return_value = False
        message = "active transaction"
    else:
        setattr(case.session, problem, {object()})
        message = "clean Session"
    reject_probe_ownership(case, "renew", RuntimeError, message)
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("problem,error,message", [
    ("missing_ticket", LookupError, "Ticket not found"),
    ("unblocked", ValueError, "does not permit reconciliation ownership"),
    ("legacy", ValueError, "does not permit reconciliation ownership"),
    ("manual", ValueError, "does not permit reconciliation ownership"),
    ("retry", ValueError, "does not permit reconciliation ownership"),
    ("stale_generation", ValueError, "does not permit reconciliation ownership"),
    ("wrong_job", ValueError, "does not permit reconciliation ownership"),
    ("wrong_error", ValueError, "does not permit reconciliation ownership"),
    ("malformed", ValueError, "Field required"),
    ("noncanonical", ValueError, "execution block has changed"),
    ("missing_action", LookupError, "RecoveryAction not found"),
    ("wrong_action_id", ValueError, "not an authorised reconciliation"),
    ("pending", ValueError, "not an authorised reconciliation"),
    ("cancelled", ValueError, "not an authorised reconciliation"),
    ("wrong_kind", ValueError, "not an authorised reconciliation"),
    ("wrong_action_job", ValueError, "does not match execution block"),
    ("wrong_action_source", ValueError, "does not match execution block"),
    ("wrong_action_step", ValueError, "does not match execution block"),
    ("wrong_action_block", ValueError, "does not match execution block"),
    ("action_before_block", ValueError, "does not match execution block"),
    ("wrong_target_attempt", ValueError, "target execution IDs"),
    ("wrong_target_run", ValueError, "target execution IDs"),
])
@pytest.mark.parametrize("operation", ["verify", "renew"])
def test_probe_ownership_requires_exact_authorised_action_and_block(clean_case, problem, error, message, operation):
    case = prepare_probe_ownership(clean_case)
    if problem == "missing_ticket":
        case.block_read.one_or_none.return_value = None
    elif problem == "unblocked":
        case.ticket.execution_block = None
        case.block_read.one_or_none.return_value = (case.ticket, False)
    elif problem == "legacy":
        del case.ticket.execution_block["id"]
    elif problem in ("manual", "retry"):
        case.ticket.execution_block["policy"] = problem
    elif problem == "stale_generation":
        case.ownership_args["execution_block_id"] = uuid4()
    elif problem == "wrong_job":
        case.ownership_args["job_id"] = uuid4()
    elif problem == "wrong_error":
        case.ticket.execution_block["error"]["code"] = "external_result_unknown"
    elif problem == "malformed":
        case.ticket.execution_block = {}
    elif problem == "noncanonical":
        case.ticket.execution_block["created_at"] = case.block.created_at.isoformat()
    elif problem == "missing_action":
        case.session.scalar.side_effect = [None]
    elif problem == "wrong_action_id":
        case.action.id = uuid4()
    elif problem in ("pending", "cancelled"):
        case.action.authorised_at = case.action.target_job_attempt_id = case.action.target_step_run_id = None
        if problem == "cancelled":
            case.action.cancelled_at = case.now
    elif problem == "wrong_kind":
        case.action.kind = "step_retry"
    elif problem in ("wrong_action_job", "wrong_action_source", "wrong_action_block"):
        setattr(case.action, {"wrong_action_job": "job_id", "wrong_action_source": "source_step_run_id",
                              "wrong_action_block": "execution_block_id"}[problem], uuid4())
    elif problem == "wrong_action_step":
        case.action.step_key = "another_step"
    elif problem == "action_before_block":
        case.action.created_at = case.block.created_at - timedelta(seconds=1)
    else:
        case.ownership_args["job_attempt_id" if problem == "wrong_target_attempt" else "step_run_id"] = uuid4()
    reject_probe_ownership(case, operation, error, message)
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("stale_state", "State version mismatch"), ("closed", "Ticket is not in_progress"),
    ("wrong_plan", "quarantine_required"), ("invalid_workflow", "quarantine_required"),
    ("changed_selection", "selected running Step"), ("idle_step", "eligible interrupted Step"),
    ("wrong_policy", "Pinned recovery policy"), ("missing_registry", "registered reconciliation handler"),
    ("normal_only", "registered reconciliation handler"), ("step_key_only", "registered reconciliation handler"),
])
def test_probe_renewal_rechecks_state_routing_and_capability(clean_case, problem, message):
    case = prepare_probe_ownership(clean_case, index=0)
    if problem == "stale_state":
        case.state.version += 1
    elif problem == "closed":
        case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
    elif problem == "wrong_plan":
        case.plan.all.return_value = [(case.job_id, uuid4())]
    elif problem == "invalid_workflow":
        case.definitions.all.return_value = []
    elif problem == "changed_selection":
        job(case)["steps"][0]["step_run_id"] = str(case.target_run.id)
    elif problem == "idle_step":
        job(case)["steps"][0].update(status="idle", step_run_id=None)
        route(case, "ready", 0)
    elif problem == "wrong_policy":
        configure_recovery(case, 0, "manual")
        route(case, "recovery_required", 0)
    else:
        registry = None if problem == "missing_registry" else HandlerRegistry()
        if registry is not None:
            registry.register(case.workflow.steps[0].handler if problem == "normal_only" else case.workflow.steps[0].key,
                              case.handler, retry_safe=True,
                              reconciliation_handler=case.probe if problem == "step_key_only" else None)
        case.service = JobRecoveryService(case.session, case.route, handler_registry=registry)
    reject_probe_ownership(case, "renew", ValueError, message)
    case.session.scalars.assert_not_called()


@pytest.mark.parametrize("problem,message", [
    ("missing_target", "JobAttempt ownership mismatch"), ("wrong_target_job", "JobAttempt ownership mismatch"),
    ("wrong_token", "Invalid lease token"), ("wrong_purpose", "purpose is not reconciliation"),
    ("ended_target", "JobAttempt is not running"), ("target_error", "JobAttempt lifecycle"),
    ("expired", "lease has expired"), ("exact_expiry", "lease has expired"), ("missing_expiry", "lease has expired"),
    ("authorisation_future", "JobAttempt lifecycle"), ("start_before_due", "JobAttempt lifecycle"),
    ("start_after_auth", "JobAttempt lifecycle"), ("wrong_attempt_no", "does not follow"),
    ("missing_probe", "exactly one probe StepRun"), ("extra_probe", "exactly one probe StepRun"),
    ("wrong_run_id", "StepRun ownership or lifecycle"), ("wrong_key", "StepRun ownership or lifecycle"),
    ("wrong_operation_key", "StepRun ownership or lifecycle"), ("probe_ended", "StepRun ownership or lifecycle"),
    ("probe_completed", "StepRun ownership or lifecycle"), ("probe_error", "StepRun ownership or lifecycle"),
    ("probe_outcome", "StepRun ownership or lifecycle"), ("probe_start", "StepRun ownership or lifecycle"),
    ("competing_attempt", "unfinished JobAttempt"), ("orphan_run", "no running owner"),
    ("source_missing", "Selected StepRun lineage"), ("source_error", "expired Step block"),
    ("source_attempt_error", "expired Step block"), ("source_lease", "expired Step block"),
    ("source_completed", "Selected StepRun lineage"), ("source_operation", "Selected StepRun lineage"),
    ("later_ended_attempt", "latest source JobAttempt"), ("prefix_overlap", "prefix overlaps"),
])
@pytest.mark.parametrize("operation", ["verify", "renew"])
def test_probe_ownership_rejects_invalid_execution_history(clean_case, problem, message, operation):
    case = prepare_probe_ownership(clean_case)
    attempt, probe = case.target_attempt, case.target_run
    if problem == "missing_target":
        case.attempts.remove(attempt)
    elif problem == "wrong_target_job":
        attempt.job_id = uuid4()
    elif problem == "wrong_token":
        case.ownership_args["lease_token"] = uuid4()
    elif problem == "wrong_purpose":
        attempt.purpose = "execution"
    elif problem == "ended_target":
        attempt.status, attempt.ended_at = "failed", case.now
    elif problem == "target_error":
        attempt.error_json = {"code": "handler_error", "message": "Unexpected."}
    elif problem in ("expired", "exact_expiry", "missing_expiry"):
        attempt.lease_expires_at = None if problem == "missing_expiry" else case.now - timedelta(seconds=int(problem == "expired"))
    elif problem == "authorisation_future":
        case.action.authorised_at = case.now + timedelta(seconds=1)
    elif problem == "start_before_due":
        attempt.started_at = case.action.not_before - timedelta(seconds=1)
    elif problem == "start_after_auth":
        attempt.started_at = case.action.authorised_at + timedelta(microseconds=1)
    elif problem == "wrong_attempt_no":
        attempt.attempt_no += 1
    elif problem == "missing_probe":
        case.runs.remove(probe)
    elif problem == "extra_probe":
        add_run(case, attempt, index=1, status="failed", select_run=False)
    elif problem == "wrong_run_id":
        probe.id = uuid4()
    elif problem == "wrong_key":
        probe.step_key = "validate_request"
    elif problem == "wrong_operation_key":
        probe.operation_key = "unrelated"
    elif problem == "probe_ended":
        probe.ended_at = case.now
    elif problem == "probe_completed":
        probe.status = "completed"
    elif problem == "probe_error":
        probe.error_json = {"code": "handler_error", "message": "Unexpected."}
    elif problem == "probe_outcome":
        probe.outcome = "valid"
    elif problem == "probe_start":
        probe.started_at += timedelta(microseconds=1)
    elif problem == "competing_attempt":
        add_attempt(case, attempt_no=attempt.attempt_no + 1)
    elif problem == "orphan_run":
        add_run(case, case.source, index=0, select_run=False)
    elif problem == "source_missing":
        case.runs.remove(case.source_run)
    elif problem == "source_error":
        case.source_run.error_json = None
    elif problem == "source_attempt_error":
        case.source.error_json = None
    elif problem == "source_lease":
        case.source.lease_expires_at = case.now
    elif problem == "source_completed":
        case.source_run.status = "completed"
    elif problem == "source_operation":
        case.source_run.operation_key = "unrelated"
    elif problem == "later_ended_attempt":
        add_attempt(case, status="failed", attempt_no=attempt.attempt_no + 1)
    else:
        case.runs[0].ended_at = case.source_run.started_at + timedelta(seconds=1)
    reject_probe_ownership(case, operation, ValueError, message)


@pytest.mark.parametrize("problem,message", [("expires", "lease has expired"), ("regresses", "clock precedes")])
def test_probe_renewal_rechecks_clock_at_write_boundary(clean_case, problem, message):
    case = prepare_probe_ownership(clean_case)
    probe_ownership_reads(case, renew_at=(case.target_attempt.lease_expires_at if problem == "expires"
                                        else case.now - timedelta(microseconds=1)))
    reject_probe_ownership(case, "renew", ValueError, message)


@pytest.mark.parametrize("phase", ["ticket", "action", "state", "history", "clock", "renew_clock"])
def test_probe_renewal_database_errors_propagate(clean_case, phase):
    case = prepare_probe_ownership(clean_case)
    error = OperationalError("SELECT", {}, RuntimeError("injected connection failure"))
    if phase == "ticket":
        case.session.execute.side_effect = error
    elif phase == "action":
        case.session.scalar.side_effect = [error]
    elif phase == "state":
        case.session.scalar.side_effect = [case.action, error]
    elif phase == "history":
        case.session.scalars.side_effect = error
    elif phase == "clock":
        case.session.scalar.side_effect = [case.action, case.state, error]
    else:
        case.session.scalar.side_effect = [case.action, case.state, case.now, error]
    reject_probe_ownership(case, "renew", OperationalError, "injected connection failure")


def test_probe_renewal_flush_failure_propagates_without_resolving_block(clean_case):
    case = prepare_probe_ownership(clean_case)
    probe_ownership_reads(case, renew_at=case.now)
    before = probe_snapshot(case)
    case.session.flush.side_effect = RuntimeError("injected renewal flush failure")
    with pytest.raises(RuntimeError, match="injected renewal flush failure"):
        renew_probe(case)
    # Only the target lease is staged; a real caller must roll it back.
    next(row for row in before[2] if row["id"] == case.target_attempt.id)["lease_expires_at"] = case.now + timedelta(seconds=60)
    assert probe_snapshot(case) == before
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    assert_no_probe_calls(case)


# Stage 9B: exercise the actual Stage 9A inspection and heartbeat with
# independent mocked Session transactions. The probe must run outside them.



@pytest.fixture
def probe_execution_case(clean_case):
    case = prepare_probe_ownership(clean_case)
    case.registry = case.service._handlers
    case.sessions, case.events = [], []
    case.active = set()
    case.transaction_failure = None
    case.resolver = Mock(side_effect=AssertionError("Probe cannot resolve normal inputs"))
    case.executor = StepExecutor(case.registry, {"ticket": case.resolver})

    def session_factory():
        session = MagicMock(spec=Session)
        number = len(case.sessions) + 1
        case.sessions.append(session)
        case.events.append((number, "open"))
        session.__enter__.return_value = session
        session.in_transaction.side_effect = lambda: number in case.active
        session.new = set()
        session.dirty = set()
        session.deleted = set()
        session.execute.side_effect = [Mock(), case.block_read, case.block_read, case.plan, case.definitions]
        attempt_read, run_read = Mock(), Mock()
        attempt_read.all.return_value = case.attempts
        run_read.all.return_value = case.runs
        session.scalars.side_effect = [attempt_read, run_read]
        session.scalar.side_effect = [case.action, case.state, case.now, case.now]

        @contextmanager
        def transaction():
            case.events.append((number, "begin"))
            case.active.add(number)
            try:
                yield
                if case.transaction_failure == (number, "commit"):
                    raise RuntimeError("sensitive commit failure")
            except BaseException:
                case.events.append((number, "rollback"))
                raise
            else:
                case.events.append((number, "commit"))
            finally:
                case.active.remove(number)

        def close(*args):
            case.events.append((number, "close"))
            if case.transaction_failure == (number, "close"):
                raise RuntimeError("sensitive cleanup failure")
            return False

        session.begin.side_effect = transaction
        session.__exit__.side_effect = close
        return session

    case.factory = Mock(side_effect=session_factory)
    case.heartbeat = LeaseRenewalService(
        case.factory, case.claim, action_id=case.action.id,
        execution_block_id=case.block.id, step_run_id=case.target_run.id,
        determine_eligible_step=case.route, handler_registry=case.registry,
    )
    try:
        yield case
    finally:
        case.heartbeat.stop()


def probe_finding(case, outcome="confirmed_completed"):
    return ReconciliationResult(
        source_step_run_id=case.source_run.id,
        reconciliation_step_run_id=case.target_run.id, outcome=outcome,
        evidence=[] if outcome == "unresolved" else [ReconciliationEvidence(
            source="database", operation_key=case.source_run.operation_key,
            reference="test-evidence-reference", observed_at=case.now,
        )],
        step_result=StepResult(status="completed") if outcome == "confirmed_completed" else None,
    )


@pytest.mark.parametrize("outcome", ["confirmed_completed", "confirmed_no_effect", "unresolved"])
def test_probe_execution_uses_committed_pre_and_post_verification(probe_execution_case, outcome):
    case = probe_execution_case
    expected = probe_finding(case, outcome)
    before = probe_snapshot(case)
    case.heartbeat.start()
    # The heartbeat may change only the target lease, never logical progress.
    next(row for row in before[2] if row["id"] == case.target_attempt.id)["lease_expires_at"] = case.target_attempt.lease_expires_at

    def investigate(inputs):
        assert case.active == set()
        assert case.events == [(n, event) for n in (1, 2) for event in ("open", "begin", "commit", "close")]
        assert inputs["source_step_run_id"] == str(case.source_run.id)
        assert inputs["reconciliation_step_run_id"] == str(case.target_run.id)
        assert inputs["operation_key"] == case.source_run.operation_key
        assert "lease_token" not in inputs
        assert all(value is None or isinstance(value, str) for value in inputs.values())
        case.events.append((0, "probe"))
        return expected

    case.probe.side_effect = investigate
    result = case.executor.execute_reconciliation(case.heartbeat)
    assert result == expected
    assert case.events == ([(n, event) for n in (1, 2) for event in ("open", "begin", "commit", "close")]
                           + [(0, "probe")] + [(3, event) for event in ("open", "begin", "commit", "close")])
    assert case.active == set()
    case.heartbeat.assert_healthy()  # remains active for the next persistence stage
    assert probe_snapshot(case) == before
    assert len({id(session) for session in case.sessions}) == 3
    case.sessions[0].flush.assert_called_once()
    for session in case.sessions:
        assert "set_config('lock_timeout'" in str(session.execute.call_args_list[0].args[0])
        assert all("COUNT(" not in sql(call.args[0]) for call in session.scalar.call_args_list)
        session.add.assert_not_called()
        session.add_all.assert_not_called()
        session.delete.assert_not_called()
    for session in case.sessions[1:]:
        session.flush.assert_not_called()
        assert session.scalar.call_count == 3
    case.handler.assert_not_called()
    case.resolver.assert_not_called()
    case.probe.assert_called_once()


@pytest.mark.parametrize("stage", ["before_start", "stopped", "different_registry"])
def test_probe_execution_requires_active_matching_heartbeat(probe_execution_case, stage):
    case = probe_execution_case
    executor = case.executor
    if stage != "before_start":
        case.heartbeat.start()
    if stage == "stopped":
        case.heartbeat.stop()
    if stage == "different_registry":
        executor = StepExecutor(HandlerRegistry())
    count = len(case.sessions)
    exception = ValueError if stage == "different_registry" else LeaseRenewalError
    message = "same HandlerRegistry" if stage == "different_registry" else "not active and confirmed"
    with pytest.raises(exception, match=message):
        executor.execute_reconciliation(case.heartbeat)
    assert len(case.sessions) == count
    assert_no_probe_calls(case)


def test_normal_heartbeat_cannot_authorise_probe_execution(probe_execution_case):
    case = probe_execution_case
    normal = LeaseRenewalService(case.factory, replace(case.claim, purpose="execution"))
    with pytest.raises(ValueError, match="requires a reconciliation claim"):
        case.executor.execute_reconciliation(normal)
    case.factory.assert_not_called()
    assert_no_probe_calls(case)


@pytest.mark.parametrize("stage,number", [("before", 2), ("after", 3)])
@pytest.mark.parametrize("failure", ["commit", "close"])
def test_unconfirmed_verification_transaction_rejects_probe_findings(probe_execution_case, stage, number, failure):
    case = probe_execution_case
    case.heartbeat.start()
    case.transaction_failure = (number, failure)
    case.probe.side_effect = lambda inputs: probe_finding(case)
    before = probe_snapshot(case)
    with pytest.raises(LeaseRenewalError, match="ownership could not be confirmed") as error:
        case.executor.execute_reconciliation(case.heartbeat)
    assert "sensitive" not in str(error.value)
    assert case.heartbeat.wait_for_failure(0)
    assert case.heartbeat.failure is not None
    assert case.probe.call_count == int(stage == "after")
    case.handler.assert_not_called()
    assert case.active == set()
    assert len(case.sessions) == number
    assert case.events[-1] == (number, "close")
    assert probe_snapshot(case) == before
    for session in case.sessions[1:]:
        session.flush.assert_not_called()


@pytest.mark.parametrize("problem", ["expired", "changed_block", "wrong_token", "changed_selection"])
@pytest.mark.parametrize("stage", ["before", "after"])
def test_probe_execution_rechecks_actual_persistent_authority(probe_execution_case, problem, stage):
    case = probe_execution_case
    case.heartbeat.start()
    expected = probe_finding(case)

    def invalidate():
        if problem == "expired":
            case.now = case.target_attempt.lease_expires_at
        elif problem == "changed_block":
            case.ticket.execution_block["id"] = str(uuid4())
        elif problem == "wrong_token":
            case.target_attempt.lease_token = uuid4()
        else:
            job(case)["steps"][1]["step_run_id"] = str(case.target_run.id)

    def investigate(inputs):
        assert not case.active
        invalidate()
        return expected

    if stage == "before":
        invalidate()
        case.probe.side_effect = lambda inputs: expected
    else:
        case.probe.side_effect = investigate
    with pytest.raises(LeaseRenewalError, match="ownership could not be confirmed"):
        case.executor.execute_reconciliation(case.heartbeat)
    assert case.heartbeat.wait_for_failure(0)
    assert case.probe.call_count == int(stage == "after")
    case.handler.assert_not_called()
    assert not case.active
    for session in case.sessions[1:]:
        session.flush.assert_not_called()
        session.add.assert_not_called()
    assert case.action.authorised_at == case.authorised_at
    assert case.target_run.status == "running"
    assert case.source_run.status == "failed"


def test_heartbeat_loss_during_probe_discards_result(probe_execution_case):
    case = probe_execution_case
    case.heartbeat.start()
    expected = probe_finding(case)
    def investigate(inputs):
        case.heartbeat.stop()
        return expected
    case.probe.side_effect = investigate
    before = probe_snapshot(case)
    with pytest.raises(LeaseRenewalError, match="not active and confirmed"):
        case.executor.execute_reconciliation(case.heartbeat)
    assert len(case.sessions) == 2  # no stale post-probe verification
    assert probe_snapshot(case) == before
    case.probe.assert_called_once()
    case.handler.assert_not_called()
