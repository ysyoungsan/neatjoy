"""Recovery assessment tests: real contracts and query compilation, mocked Session.

No external handlers, CrewAI kickoff, recovery mutation or database effects.
The routing callback is the same contract used by JobFlowManager; tests
supply explicit routing decisions to isolate assessment from CrewAI.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryConfig
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import WorkflowDefinition
from schemas import RecoveryAssessment
from services.job_recovery import JobRecoveryService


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
    session.scalar.side_effect = [state, now]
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


@pytest.mark.parametrize("policy", ["manual", "reconcile"])
def test_existing_block_precedes_state_and_history(case, policy):
    fields = {} if policy == "manual" else dict(job_id=case.job_id,
                step_key="validate_request", source_step_run_id=uuid4())
    block = ExecutionBlock(policy=policy, created_at=case.now,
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
