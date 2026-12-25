from dataclasses import replace
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.job_output import JobOutputRepository
from backend_core.repositories.step_run import (
    FinalisedStepRun, StagedStepRun, StepRunRepository,
)
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult, WorkflowDefinition


@pytest.fixture
def repository_case():
    ticket_id = uuid4()
    job_id = uuid4()
    workflow_id = uuid4()
    attempt_id = uuid4()
    lease_token = uuid4()
    step_run_id = uuid4()
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)

    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "validate_request",
                "type": "function",
                "handler": "validate_request",
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    })

    state = SimpleNamespace(
        version=5,
        data={
            "ticket": {
                "id": str(ticket_id),
                "type": "booking",
                "status": "in_progress",
            },
            "jobs": [
                {
                    "id": str(uuid4()),
                    "workflow_id": str(uuid4()),
                    "status": "completed",
                    "steps": [
                        {
                            "key": "previous_step",
                            "status": "completed",
                            "step_run_id": str(uuid4()),
                        },
                    ],
                },
                {
                    "id": str(job_id),
                    "workflow_id": str(workflow_id),
                    "status": "running",
                    "steps": [
                        {"key": step.key, "status": "idle"}
                        for step in workflow.steps
                    ],
                },
            ],
            "outputs": {"previous_output": str(uuid4())},
        },
    )

    attempt = SimpleNamespace(
        id=attempt_id,
        job_id=job_id,
        purpose="execution",
        status="running",
        ended_at=None,
        lease_token=lease_token,
        lease_expires_at=now + timedelta(minutes=5),
    )

    job_record = SimpleNamespace(
        id=job_id,
        ticket_id=ticket_id,
        workflow_id=workflow_id,
    )

    workflow_record = SimpleNamespace(
        id=workflow_id,
        definition=workflow.model_dump(mode="json"),
    )

    session = Mock(spec=Session)
    session.in_transaction.return_value = True

    # Match the read order in start_step_run().
    # First query: execution_block IS NOT NULL (False = unblocked).
    session.scalar.side_effect = [
        False, state, attempt, now,
    ]
    session.get.side_effect = [job_record, workflow_record]

    created_runs = []
    session.add.side_effect = created_runs.append

    # Simulate the database/ORM assigning an ID on flush.
    def flush():
        for run in created_runs:
            if run.id is None:
                run.id = step_run_id

    session.flush.side_effect = flush

    selector = Mock(return_value="validate_request")
    repository = StepRunRepository(session)

    return SimpleNamespace(
        repository=repository,
        session=session,
        state=state,
        attempt=attempt,
        job_record=job_record,
        workflow_record=workflow_record,
        workflow=workflow,
        now=now,
        step_run_id=step_run_id,
        created_runs=created_runs,
        selector=selector,
        kwargs={
            "ticket_id": ticket_id,
            "job_id": job_id,
            "job_attempt_id": attempt_id,
            "lease_token": lease_token,
            "expected_state_version": 5,
            "step": workflow.steps[0],
            "select_ready_step": selector,
        },
    )


def assert_rejected(case, error_type, message):
    """A rejected start must not write records or mutate State."""
    original_data = deepcopy(case.state.data)
    original_version = case.state.version

    with pytest.raises(error_type, match=message):
        case.repository.start_step_run(**case.kwargs)

    assert case.state.data == original_data
    assert case.state.version == original_version
    assert case.created_runs == []
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 1: Successful StepRun creation

def test_start_step_run(repository_case):
    case = repository_case
    original = StateData.model_validate(case.state.data)

    started = case.repository.start_step_run(**case.kwargs)

    case.session.add.assert_called_once()
    assert len(case.created_runs) == 1
    run = case.created_runs[0]

    assert run.id is not None
    assert run.id == started.step_run_id
    assert run.job_attempt_id == case.kwargs["job_attempt_id"]
    assert run.step_key == "validate_request"
    assert run.status == "running"
    assert run.outcome is None
    assert run.ended_at is None
    assert run.error_json is None
    assert run.started_at == case.now
    assert run.operation_key == (
        f"{case.kwargs['job_id']}:validate_request"
    )
    assert started.operation_key == run.operation_key

    assert case.state.version == 6
    assert started.state_version == 6
    saved = StateData.model_validate(case.state.data)
    assert started.state_data == saved

    current_job = saved.jobs[1]
    assert current_job.id == case.kwargs["job_id"]
    assert current_job.status == "running"
    assert current_job.steps[0].status == "running"
    assert current_job.steps[0].step_run_id == run.id
    assert current_job.steps[0].outcome is None

    # Other progress and previously produced outputs are preserved.
    assert saved.ticket == original.ticket
    assert saved.jobs[0] == original.jobs[0]
    assert current_job.steps[1] == original.jobs[1].steps[1]
    assert saved.outputs == original.outputs

    case.selector.assert_called_once_with(
        case.workflow, original.jobs[1],
    )

    # Verify SQL generation only (not actual database locking).
    assert_ticket_guard_query(case)
    for query_call in case.session.scalar.call_args_list[:3]:
        sql = str(query_call.args[0].compile(
            dialect=postgresql.dialect(),
        ))
        assert "FOR UPDATE" in sql.upper()

    assert case.session.flush.call_count == 2
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 2: Active transaction required

def test_transaction_required(repository_case):
    case = repository_case
    case.session.in_transaction.return_value = False

    assert_rejected(
        case, RuntimeError, "An active transaction is required",
    )
    case.session.scalar.assert_not_called()


# Test 3: Missing database records

@pytest.mark.parametrize(
    "record, message",
    [
        ("ticket", "Ticket not found"),
        ("state", "State not found"),
        ("attempt", "JobAttempt not found"),
        ("job", "Job not found"),
        ("workflow", "Workflow not found"),
    ],
)
def test_missing_database_record(repository_case, record, message):
    case = repository_case

    reads = [False, case.state, case.attempt, case.now]
    if record in ("ticket", "state", "attempt"):
        reads[["ticket", "state", "attempt"].index(record)] = None
        case.session.scalar.side_effect = reads
    elif record == "job":
        case.session.get.side_effect = [None, case.workflow_record]
    else:
        case.session.get.side_effect = [case.job_record, None]

    assert_rejected(case, LookupError, message)


# Test 4: Stale State version

def test_stale_state_version(repository_case):
    case = repository_case
    case.kwargs["expected_state_version"] = 4

    assert_rejected(case, ValueError, "State version mismatch")
    case.selector.assert_not_called()


# Test 5: Invalid lease token

def test_invalid_lease_token(repository_case):
    case = repository_case
    case.kwargs["lease_token"] = uuid4()

    assert_rejected(case, ValueError, "Invalid lease token")
    case.selector.assert_not_called()


# Test 6: Expired or missing execution lease

@pytest.mark.parametrize(
    "seconds_remaining",
    [-1, 0, None],
    ids=["expired", "exact_expiry", "missing_expiry"],
)
def test_expired_lease(repository_case, seconds_remaining):
    case = repository_case
    case.attempt.lease_expires_at = (
        None if seconds_remaining is None
        else case.now + timedelta(seconds=seconds_remaining)
    )

    assert_rejected(case, ValueError, "Execution lease has expired")


# Test 7: Invalid JobAttempt ownership or lifecycle

@pytest.mark.parametrize(
    "problem, message",
    [
        ("wrong_job", "JobAttempt ownership mismatch"),
        ("not_running", "JobAttempt is not running"),
        ("already_ended", "JobAttempt is not running"),
    ],
)
def test_invalid_job_attempt(repository_case, problem, message):
    case = repository_case
    if problem == "wrong_job":
        case.attempt.job_id = uuid4()
    elif problem == "not_running":
        case.attempt.status = "yielded"
    else:
        case.attempt.ended_at = case.now

    assert_rejected(case, ValueError, message)


# Test 8: Step not eligible according to JobFlow routing

@pytest.mark.parametrize(
    "eligible_key",
    [None, "generate_quote"],
    ids=["no_ready_step", "another_step_ready"],
)
def test_ineligible_step(repository_case, eligible_key):
    case = repository_case
    case.selector.return_value = eligible_key

    assert_rejected(case, ValueError, "Step is not eligible")


# Test 9: Reject a duplicate start even if selector returns the key

def test_step_already_running(repository_case):
    case = repository_case
    case.state.data["jobs"][1]["steps"][0].update(
        status="running",
        step_run_id=str(uuid4()),
    )

    assert_rejected(case, ValueError, "Step is not idle")


# Test 10: Step must match its pinned Workflow definition

def test_pinned_step_definition_mismatch(repository_case):
    case = repository_case
    case.kwargs["step"] = case.workflow.steps[0].model_copy(
        update={"handler": "different_handler"},
    )

    assert_rejected(case, ValueError, "Step definition mismatch")
    case.selector.assert_not_called()


# Test 11: Previous Jobs must succeed before starting this Job

def test_previous_job_not_completed(repository_case):
    case = repository_case
    case.state.data["jobs"][0]["status"] = "waiting"
    case.state.data["jobs"][0]["steps"][0]["status"] = "waiting"

    assert_rejected(case, ValueError, "Previous Jobs are not completed")
    case.selector.assert_not_called()


# StepRun finalisation tests

def prepare_finalisation_case(case):

    # Create the real ORM StepRun through the existing start operation.
    started = case.repository.start_step_run(**case.kwargs)
    run = case.created_runs[0]

    case.session.reset_mock()
    case.finalised_at = case.now + timedelta(seconds=5)
    case.session.scalar.side_effect = [
        False, case.state, case.attempt,
        run, case.finalised_at,
    ]
    case.session.get.side_effect = [case.job_record, case.workflow_record]
    case.run = run
    case.transition_resolver = Mock(return_value="generate_quote")
    case.finalisation_kwargs = {
        "ticket_id": case.kwargs["ticket_id"],
        "job_id": case.kwargs["job_id"],
        "job_attempt_id": case.kwargs["job_attempt_id"],
        "lease_token": case.kwargs["lease_token"],
        "expected_state_version": started.state_version,
        "step_run_id": started.step_run_id,
        "result": StepResult(status="completed"),
        "resolve_transition": case.transition_resolver,
    }
    return case


@pytest.fixture
def finalisation_case(repository_case):
    return prepare_finalisation_case(repository_case)


# Test 12: Map the StepResult to the actual execution record.

@pytest.mark.parametrize(
    "result_status, expected_status, error",
    [
        ("completed", "completed", None),
        ("waiting", "yielded", None),
        ("failed", "failed", ErrorData(code="handler_error", message="Handler execution failed.")),
    ],
)
def test_stage_step_run_result(
    finalisation_case, result_status, expected_status, error,
):
    case = finalisation_case
    original_data = deepcopy(case.state.data)
    case.finalisation_kwargs.update(
        result=StepResult(status=result_status), error=error,
    )

    staged = case.repository._stage_step_run_finalisation(
        **case.finalisation_kwargs,
    )

    assert staged.step_run is case.run
    assert staged.state is case.state
    assert staged.state_data == StateData.model_validate(original_data)
    assert staged.job_index == 1
    assert staged.step_index == 0
    assert staged.result.status == result_status
    assert case.run.status == expected_status
    assert case.run.outcome is None
    assert case.run.started_at == case.now
    assert case.run.ended_at == case.finalised_at
    assert case.run.error_json == (error.model_dump(mode="json") if error is not None else None)
    assert case.run.operation_key == f"{case.kwargs['job_id']}:validate_request"

    if result_status == "completed":
        assert staged.target == "generate_quote"
        case.transition_resolver.assert_called_once_with(
            case.workflow, "validate_request", None,
        )
    else:
        assert staged.target is None
        case.transition_resolver.assert_not_called()

    # Only stage the execution record; the atomic coordinator will save
    # outputs and State in the same transaction before committing.
    assert case.state.data == original_data
    assert case.state.version == 6
    assert_ticket_guard_query(case)
    for query_call in case.session.scalar.call_args_list[:4]:
        sql = str(query_call.args[0].compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE" in sql.upper()
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 13: A business decline is a completed StepRun, not a failure.

def test_stage_business_decline(repository_case):
    case = repository_case
    definition = case.workflow.model_dump(mode="json")
    definition["steps"][0]["transitions"] = {
        "valid": "generate_quote", "declined": "$declined",
    }
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.workflow_record.definition = definition
    case.kwargs["step"] = case.workflow.steps[0]
    case = prepare_finalisation_case(case)
    case.transition_resolver.return_value = "$declined"
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome="declined",
    )

    staged = case.repository._stage_step_run_finalisation(
        **case.finalisation_kwargs,
    )
    assert case.run.status == "completed"
    assert case.run.outcome == "declined"
    assert staged.target == "$declined"
    case.transition_resolver.assert_called_once_with(
        WorkflowDefinition.model_validate(definition),
        "validate_request", "declined",
    )
    case.session.commit.assert_not_called()


def assert_finalisation_rejected(case, error_type, message):
    original_data = deepcopy(case.state.data)
    original_version = case.state.version
    run_fields = ("status", "outcome", "started_at", "ended_at", "error_json")
    original_run = {key: deepcopy(getattr(case.run, key)) for key in run_fields}

    with pytest.raises(error_type, match=message):
        case.repository._stage_step_run_finalisation(**case.finalisation_kwargs)

    assert case.state.data == original_data
    assert case.state.version == original_version
    assert {key: getattr(case.run, key) for key in run_fields} == original_run
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 14: Reject invalid execution ownership or State.

@pytest.mark.parametrize(
    "problem, error_type, message",
    [
        ("no_transaction", RuntimeError, "An active transaction is required"),
        ("stale_version", ValueError, "State version mismatch"),
        ("wrong_lease", ValueError, "Invalid lease token"),
        ("expired_lease", ValueError, "Execution lease has expired"),
        ("missing_lease", ValueError, "Execution lease has expired"),
        ("wrong_attempt_job", ValueError, "JobAttempt ownership mismatch"),
        ("ended_attempt", ValueError, "JobAttempt is not running"),
        ("missing_run", LookupError, "StepRun not found"),
        ("wrong_run_attempt", ValueError, "StepRun ownership mismatch"),
        ("ended_run", ValueError, "StepRun is not running"),
        ("wrong_state_run", ValueError, "State StepRun mismatch"),
        ("no_running_step", ValueError, "Expected exactly one running Step"),
        ("wrong_workflow", ValueError, "Workflow ID mismatch"),
        ("previous_job_waiting", ValueError, "Previous Jobs are not completed"),
    ],
)
def test_reject_step_run_finalisation(finalisation_case, problem, error_type, message):
    case = finalisation_case
    if problem == "no_transaction":
        case.session.in_transaction.return_value = False
    elif problem == "stale_version":
        case.finalisation_kwargs["expected_state_version"] = 5
    elif problem == "wrong_lease":
        case.finalisation_kwargs["lease_token"] = uuid4()
    elif problem == "expired_lease":
        case.attempt.lease_expires_at = case.finalised_at
    elif problem == "missing_lease":
        case.attempt.lease_expires_at = None
    elif problem == "wrong_attempt_job":
        case.attempt.job_id = uuid4()
    elif problem == "ended_attempt":
        case.attempt.ended_at = case.now
    elif problem == "missing_run":
        case.session.scalar.side_effect = [
            False, case.state, case.attempt, None,
        ]
    elif problem == "wrong_run_attempt":
        case.run.job_attempt_id = uuid4()
    elif problem == "ended_run":
        case.run.ended_at = case.now
    elif problem == "wrong_state_run":
        case.state.data["jobs"][1]["steps"][0]["step_run_id"] = str(uuid4())
    elif problem == "no_running_step":
        case.state.data["jobs"][1]["steps"][0].update(
            status="idle", step_run_id=None,
        )
    elif problem == "wrong_workflow":
        case.job_record.workflow_id = uuid4()
    elif problem == "previous_job_waiting":
        case.state.data["jobs"][0]["status"] = "waiting"

    assert_finalisation_rejected(case, error_type, message)


# Test 15: Reject a transition error before changing the execution record.

def test_invalid_finalisation_outcome(finalisation_case):
    case = finalisation_case
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome="unexpected",
    )
    case.transition_resolver.side_effect = ValueError("unexpected outcome")
    assert_finalisation_rejected(case, ValueError, "unexpected outcome")


# Test 16: Reject inconsistent result metadata.

@pytest.mark.parametrize(
    "result, error, message",
    [
        (StepResult(status="completed"), ErrorData(code="handler_error", message="Handler error."), "ErrorData is only allowed"),
        (StepResult(status="failed"), None, "Failed steps require ErrorData"),
        (StepResult(status="failed", outputs={"quote": 1}), None, "Failed steps cannot produce outputs"),
        (StepResult(status="waiting").model_copy(update={"outcome": "approved"}), None, "Outcome is only allowed"),
    ],
)
def test_invalid_finalisation_result(finalisation_case, result, error, message):
    case = finalisation_case
    case.finalisation_kwargs.update(result=result, error=error)
    assert_finalisation_rejected(case, ValueError, message)
    case.session.scalar.assert_not_called()


# Atomic State update tests (staging only; no database commit).

@pytest.fixture
def state_update_case():
    run_id = uuid4()
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {"key": "validate_request", "type": "function", "handler": "validate_request"},
            {"key": "assess_condition", "type": "agent", "handler": "assess_condition",
             "transitions": {
                 "requires_review": "owner_review", "regular": "generate_quote",
                 "already_processed": "$completed", "declined": "$declined",
             },
             "outputs": [
                 {"key": "assessment", "type": "value", "required": False},
             ]},
            {"key": "owner_review", "type": "approval", "handler": "owner_review"},
            {"key": "generate_quote", "type": "function", "handler": "generate_quote"},
        ],
    })
    state_data = StateData.model_validate({
        "ticket": {"id": str(uuid4()), "type": "booking", "status": "in_progress"},
        "jobs": [
            {"id": str(uuid4()), "workflow_id": str(uuid4()), "status": "completed",
             "steps": [{"key": "previous_step", "status": "completed", "step_run_id": str(uuid4())}]},
            {"id": str(uuid4()), "workflow_id": str(uuid4()), "job_context_id": str(uuid4()),
             "status": "running", "steps": [
                 {"key": "validate_request", "status": "completed", "step_run_id": str(uuid4())},
                 {"key": "assess_condition", "status": "running", "step_run_id": str(run_id)},
                 {"key": "owner_review", "status": "idle"},
                 {"key": "generate_quote", "status": "idle"},
             ]},
            {"id": str(uuid4()), "workflow_id": str(uuid4()), "status": "idle",
             "steps": [{"key": "arrange_appointment", "status": "idle"}]},
        ],
        "outputs": {"assessment": str(uuid4()), "previous_output": str(uuid4())},
    })
    state = SimpleNamespace(data=state_data.model_dump(mode="json"), version=6)
    run = SimpleNamespace(id=run_id, step_key="assess_condition", status="completed",
                          outcome="regular", ended_at=now)
    result = StepResult(status="completed", outcome="regular",
                        outputs={"assessment": {"condition": "regular"}})
    staged = StagedStepRun(
        step_run=run, state=state, state_data=state_data, job_index=1, step_index=1,
        target="generate_quote", result=result, step_definition=workflow.steps[1],
    )
    session = Mock(spec=Session)
    session.in_transaction.return_value = True
    return SimpleNamespace(
        repository=StepRunRepository(session), session=session, state=state,
        staged=staged, run=run, output_ids={"assessment": uuid4()},
    )


def set_state_update_result(case, status, outcome, target):
    outputs = {} if status == "failed" else {"assessment": {"condition": "regular"}}
    result = StepResult(status=status, outcome=outcome, outputs=outputs)
    case.staged = replace(case.staged, result=result, target=target)
    case.run.status = {"completed": "completed", "waiting": "yielded", "failed": "failed"}[status]
    case.run.outcome = outcome
    if status == "failed":
        case.output_ids = {}


def assert_state_update_rejected(case, error_type, message):
    original_data = deepcopy(case.state.data)
    original_version = case.state.version
    with pytest.raises(error_type, match=message):
        case.repository._stage_state_update(case.staged, case.output_ids)
    assert case.state.data == original_data
    assert case.state.version == original_version
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 17: Status mapping, forward transitions and preservation of unrelated State.
@pytest.mark.parametrize(
    "status, outcome, target, job_status, remaining_statuses",
    [
        ("completed", "requires_review", "owner_review", "running", ("idle", "idle")),
        ("completed", "regular", "generate_quote", "running", ("skipped", "idle")),
        ("completed", "already_processed", "$completed", "completed", ("skipped", "skipped")),
        ("completed", "declined", "$declined", "completed", ("idle", "idle")),
        ("waiting", None, None, "waiting", ("idle", "idle")),
        ("failed", None, None, "failed", ("idle", "idle")),
    ],
    ids=["next", "forward_skip", "early_completion", "declined", "waiting", "failed"],
)
def test_stage_state_result(state_update_case, status, outcome, target, job_status, remaining_statuses):
    case = state_update_case
    set_state_update_result(case, status, outcome, target)
    original = case.staged.state_data.model_copy(deep=True)
    updated = case.repository._stage_state_update(case.staged, case.output_ids)
    assert updated == StateData.model_validate(case.state.data)
    assert case.state.version == 7
    assert updated.ticket == original.ticket
    assert updated.jobs[0] == original.jobs[0]
    assert updated.jobs[2] == original.jobs[2]
    job = updated.jobs[1]
    assert job.status == job_status
    assert job.outcome == ("declined" if target == "$declined" else None)
    assert job.id == original.jobs[1].id
    assert job.workflow_id == original.jobs[1].workflow_id
    assert job.job_context_id == original.jobs[1].job_context_id
    assert job.steps[0] == original.jobs[1].steps[0]
    assert job.steps[1].status == status
    assert job.steps[1].outcome == outcome
    assert job.steps[1].step_run_id == case.run.id
    assert tuple(step.status for step in job.steps[2:]) == remaining_statuses
    for step in job.steps[2:]:
        assert step.step_run_id is None
        assert step.outcome is None
    assert updated.outputs == {**original.outputs, **case.output_ids}
    assert case.staged.state_data == original
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 18: Reused output retains the existing selection.
def test_state_reuses_output_selection(state_update_case):
    case = state_update_case
    case.output_ids = {"assessment": case.staged.state_data.outputs["assessment"]}
    updated = case.repository._stage_state_update(case.staged, case.output_ids)
    assert updated.outputs == case.staged.state_data.outputs
    assert case.state.version == 7


# Test 19: Reject invalid or unresolved transition destinations.
@pytest.mark.parametrize(
    "status, outcome, target, error",
    [
        ("completed", "regular", None, "Unknown resolved transition destination"),
        ("completed", "regular", "unknown_step", "Unknown resolved transition destination"),
        ("completed", "regular", "$next", "Unknown resolved transition destination"),
        ("completed", "regular", "validate_request", "Transition must point forward"),
        ("completed", "regular", "assess_condition", "Transition must point forward"),
        ("waiting", None, "generate_quote", "Unfinished Step cannot have a transition"),
        ("failed", None, "$completed", "Unfinished Step cannot have a transition"),
    ],
)
def test_invalid_state_update_transition(state_update_case, status, outcome, target, error):
    case = state_update_case
    set_state_update_result(case, status, outcome, target)
    assert_state_update_rejected(case, ValueError, error)


# Test 20: Output selections must correspond to the result and contain UUIDs.
@pytest.mark.parametrize(
    "problem, error",
    [
        ("missing", "Output selection keys do not match result"),
        ("extra", "Output selection keys do not match result"),
        ("invalid_id", "Output selections must be UUIDs"),
    ],
)
def test_invalid_state_output_selection(state_update_case, problem, error):
    case = state_update_case
    if problem == "missing":
        case.output_ids.clear()
    elif problem == "extra":
        case.output_ids["unknown_output"] = uuid4()
    else:
        case.output_ids["assessment"] = "not-a-uuid"
    assert_state_update_rejected(case, ValueError, error)


# Test 21: Do not overwrite State changed since the staging snapshot.
def test_staged_state_snapshot_mismatch(state_update_case):
    case = state_update_case
    case.state.data["outputs"]["new_output"] = str(uuid4())
    assert_state_update_rejected(case, ValueError, "Staged State snapshot mismatch")


# Test 22: Cannot skip an executed Step or advance to an already executed Step.
@pytest.mark.parametrize(
    "step_index, error",
    [(2, "Cannot skip executed step"), (3, "Next Step is not idle")],
)
def test_state_update_reject_executed_destination(state_update_case, step_index, error):
    case = state_update_case
    data = case.staged.state_data.model_dump(mode="json")
    data["jobs"][1]["steps"][step_index].update(status="completed", step_run_id=str(uuid4()))
    state_data = StateData.model_validate(data)
    case.state.data = state_data.model_dump(mode="json")
    case.staged = replace(case.staged, state_data=state_data)
    assert_state_update_rejected(case, ValueError, error)


# Test 23: State updates require an active transaction.
def test_state_update_transaction_required(state_update_case):
    case = state_update_case
    case.session.in_transaction.return_value = False
    assert_state_update_rejected(case, RuntimeError, "An active transaction is required")


# Test 24: Reapplying the same staged update must not increment the version twice.
def test_state_update_cannot_be_applied_twice(state_update_case):
    case = state_update_case
    case.repository._stage_state_update(case.staged, case.output_ids)
    assert case.state.version == 7
    assert_state_update_rejected(case, ValueError, "Staged State snapshot mismatch")
    assert case.state.version == 7


# Test 25: Staged execution must still agree with the saved running Step.
@pytest.mark.parametrize("field", ["id", "status", "outcome", "ended_at"])
def test_state_update_invalid_staged_run(state_update_case, field):
    case = state_update_case
    value = {"id": uuid4(), "status": "running", "outcome": "declined", "ended_at": None}[field]
    setattr(case.run, field, value)
    assert_state_update_rejected(case, ValueError, "Invalid staged StepRun")


# Complete finalisation tests. The Session is mocked: these tests verify
# orchestration and staged changes, not real PostgreSQL commit/rollback.

@pytest.fixture
def complete_finalisation_case(repository_case, request):
    case = repository_case
    decline_outcome = getattr(request, "param", "declined")
    definition = case.workflow.model_dump(mode="json")
    definition["steps"][0]["transitions"] = {
        "valid": "generate_quote",
        "already_processed": "$completed",
        decline_outcome: "$declined",
    }
    definition["steps"][0]["outputs"] = [
        {"key": "approval", "type": "reference", "entity": "Approval", "required": False},
    ]
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.workflow_record.definition = definition
    case.kwargs["step"] = case.workflow.steps[0]
    case = prepare_finalisation_case(case)

    case.created_outputs = []
    case.session.add_all.side_effect = case.created_outputs.extend

    # Simulate ORM-assigned output IDs on flush.
    def flush_outputs():
        for output in case.created_outputs:
            if output.id is None:
                output.id = uuid4()

    case.session.flush.side_effect = flush_outputs
    case.approval = {"entity": "Approval", "id": str(uuid4())}
    case.decline_outcome = decline_outcome
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome="valid", outputs={"approval": case.approval},
    )
    return case


# Test 26: Complete finalisation using all three real staging methods.
@pytest.mark.parametrize(
    "status, outcome, target, job_status, next_status, run_status, publish",
    [
        ("completed", "valid", "generate_quote", "running", "idle", "completed", True),
        ("completed", "already_processed", "$completed", "completed", "skipped", "completed", True),
        ("completed", "declined", "$declined", "completed", "idle", "completed", False),
        ("waiting", None, None, "waiting", "idle", "yielded", True),
        ("failed", None, None, "failed", "idle", "failed", False),
    ],
    ids=["advance", "early_completion", "declined", "waiting", "failed"],
)
def test_complete_finalisation(
    complete_finalisation_case, status, outcome, target,
    job_status, next_status, run_status, publish,
):
    case = complete_finalisation_case
    before = StateData.model_validate(case.state.data)
    outputs = {"approval": case.approval} if publish else {}
    error = (
        ErrorData(code="handler_error", message="Handler execution failed.")
        if status == "failed" else None
    )
    case.finalisation_kwargs.update(
        result=StepResult(status=status, outcome=outcome, outputs=outputs),
        error=error,
    )
    case.transition_resolver.return_value = target

    finalised = case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert isinstance(finalised, FinalisedStepRun)
    assert finalised.state_version == case.state.version == 7
    assert finalised.state_data == StateData.model_validate(case.state.data)
    assert case.run.status == run_status
    assert case.run.outcome == outcome
    assert case.run.ended_at == case.finalised_at
    assert case.run.error_json == (error.model_dump(mode="json") if error is not None else None)
    assert finalised.state_data.ticket == before.ticket
    assert finalised.state_data.jobs[0] == before.jobs[0]
    job = finalised.state_data.jobs[1]
    assert job.status == job_status
    assert job.outcome == ("declined" if target == "$declined" else None)
    assert job.steps[0].status == status
    assert job.steps[0].outcome == outcome
    assert job.steps[0].step_run_id == case.run.id
    assert job.steps[1].status == next_status
    assert job.steps[1].step_run_id is None

    if publish:
        assert len(case.created_outputs) == 1
        output = case.created_outputs[0]
        assert output.job_id == job.id
        assert output.produced_by_step_run_id == case.run.id
        assert output.key == "approval"
        assert output.type == "reference"
        assert output.value_json == case.approval
        assert finalised.state_data.outputs == {**before.outputs, "approval": output.id}
        case.session.add_all.assert_called_once()
        assert case.session.flush.call_count == 2
    else:
        assert finalised.state_data.outputs == before.outputs
        case.session.add_all.assert_not_called()
        case.session.flush.assert_called_once_with()

    if status == "completed":
        case.transition_resolver.assert_called_once_with(case.workflow, "validate_request", outcome)
    else:
        case.transition_resolver.assert_not_called()
    # Transaction ownership belongs to the caller.
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 27: Reuse a selected output produced by an earlier yielded StepRun.
# This simulates existing provenance; starting a waiting Step is not tested here.
def test_complete_finalisation_reuses_output(complete_finalisation_case):
    case = complete_finalisation_case
    prior_attempt = SimpleNamespace(id=uuid4(), job_id=case.job_record.id)
    prior_run = SimpleNamespace(
        id=uuid4(), job_attempt_id=prior_attempt.id, step_key=case.run.step_key,
        status="yielded", ended_at=case.now,
    )
    prior_output = SimpleNamespace(
        id=uuid4(), job_id=case.job_record.id, produced_by_step_run_id=prior_run.id,
        key="approval", type="reference", value_json=deepcopy(case.approval),
    )
    case.state.data["outputs"]["approval"] = str(prior_output.id)
    records = {
        (Job, case.job_record.id): case.job_record,
        (Workflow, case.workflow_record.id): case.workflow_record,
        (JobOutput, prior_output.id): prior_output,
        (StepRun, prior_run.id): prior_run,
        (JobAttempt, prior_attempt.id): prior_attempt,
    }
    case.session.get.side_effect = lambda cls, record_id, **kwargs: records.get((cls, record_id))
    before = StateData.model_validate(case.state.data)

    finalised = case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert finalised.state_version == 7
    assert finalised.state_data.outputs == before.outputs
    assert prior_output.produced_by_step_run_id == prior_run.id
    assert prior_run.status == "yielded"
    assert case.run.status == "completed"
    case.session.add_all.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 28: All stages use the same Session in the required order.
def test_finalisation_stage_order(complete_finalisation_case, monkeypatch):
    case = complete_finalisation_case
    events = []
    stage_run = case.repository._stage_step_run_finalisation
    stage_outputs = JobOutputRepository.stage_outputs
    stage_state = case.repository._stage_state_update
    flush = case.session.flush.side_effect

    def record_run(**kwargs):
        events.append("step_run")
        return stage_run(**kwargs)

    def record_outputs(repository, staged):
        assert repository._session is case.session
        events.append("outputs")
        return stage_outputs(repository, staged)

    def record_state(staged, output_ids):
        events.append("state")
        return stage_state(staged, output_ids)

    def record_flush():
        events.append("flush")
        flush()

    monkeypatch.setattr(case.repository, "_stage_step_run_finalisation", record_run)
    monkeypatch.setattr(JobOutputRepository, "stage_outputs", record_outputs)
    monkeypatch.setattr(case.repository, "_stage_state_update", record_state)
    case.session.flush.side_effect = record_flush

    case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert events == ["step_run", "outputs", "flush", "state", "flush"]
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 29: Invalid execution ownership/version prevents subsequent writes.
@pytest.mark.parametrize(
    "problem, error_type, message",
    [
        ("no_transaction", RuntimeError, "An active transaction is required"),
        ("stale_version", ValueError, "State version mismatch"),
        ("invalid_lease", ValueError, "Invalid lease token"),
    ],
)
def test_complete_finalisation_rejects_invalid_start(
    complete_finalisation_case, monkeypatch, problem, error_type, message,
):
    case = complete_finalisation_case
    original = deepcopy(case.state.data)
    output_stage = Mock()
    state_stage = Mock()
    monkeypatch.setattr(JobOutputRepository, "stage_outputs", output_stage)
    monkeypatch.setattr(case.repository, "_stage_state_update", state_stage)
    if problem == "no_transaction":
        case.session.in_transaction.return_value = False
    elif problem == "stale_version":
        case.finalisation_kwargs["expected_state_version"] = 5
    else:
        case.finalisation_kwargs["lease_token"] = uuid4()

    with pytest.raises(error_type, match=message):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    output_stage.assert_not_called()
    state_stage.assert_not_called()
    assert case.run.status == "running"
    assert case.state.data == original
    assert case.state.version == 6
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 30: Invalid output prevents State staging. The caller must roll back
# the already-staged StepRun changes; a mock cannot simulate ORM rollback.
def test_complete_finalisation_output_error(complete_finalisation_case, monkeypatch):
    case = complete_finalisation_case
    original = deepcopy(case.state.data)
    state_stage = Mock()
    monkeypatch.setattr(case.repository, "_stage_state_update", state_stage)
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome="valid", outputs={"undeclared": True},
    )

    with pytest.raises(ValueError, match="Undeclared output"):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    state_stage.assert_not_called()
    assert case.state.data == original
    assert case.state.version == 6
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 31: A State update error propagates after output staging.
def test_complete_finalisation_state_error(complete_finalisation_case):
    case = complete_finalisation_case
    original = deepcopy(case.state.data)
    # Deliberately simulate an invalid resolved destination.
    case.transition_resolver.return_value = "unknown_step"

    with pytest.raises(ValueError, match="Unknown resolved transition destination"):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert len(case.created_outputs) == 1
    assert case.state.data == original
    assert case.state.version == 6
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 32: A final flush failure must not be reported as success.
def test_complete_finalisation_flush_error(complete_finalisation_case):
    case = complete_finalisation_case
    flush_outputs = case.session.flush.side_effect

    def flush():
        if case.state.version == 7:
            raise RuntimeError("Final flush failed")
        flush_outputs()

    case.session.flush.side_effect = flush

    with pytest.raises(RuntimeError, match="Final flush failed"):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert case.session.flush.call_count == 2
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    # In-memory mocks may still contain staged changes. Real rollback is
    # the responsibility of the caller's transaction context manager.


# Status-refactoring regression tests.


@pytest.mark.parametrize("ticket_status", ["open", "closed"])
def test_start_requires_in_progress_ticket(repository_case, ticket_status):
    case = repository_case
    case.state.data["ticket"].update(
        status=ticket_status,
        closure_reason="cancelled" if ticket_status == "closed" else None,
    )
    assert_rejected(case, ValueError, "Ticket is not in_progress")
    case.selector.assert_not_called()


@pytest.mark.parametrize("ticket_status", ["open", "closed"])
def test_finalisation_requires_in_progress_ticket(finalisation_case, ticket_status):
    case = finalisation_case
    case.state.data["ticket"].update(
        status=ticket_status,
        closure_reason="cancelled" if ticket_status == "closed" else None,
    )
    assert_finalisation_rejected(case, ValueError, "Ticket is not in_progress")
    case.transition_resolver.assert_not_called()


def test_start_blocks_after_declined_job(repository_case):
    case = repository_case
    previous = case.state.data["jobs"][0]
    previous["outcome"] = "declined"
    previous["steps"][0]["outcome"] = "declined"
    # Both Jobs satisfy the progress schema, but execution of the next
    # Job must be prevented after the earlier terminal business decline.
    assert StateData.model_validate(case.state.data).jobs[0].status == "completed"
    assert_rejected(case, ValueError, "Previous Job has declined outcome")
    case.selector.assert_not_called()


def test_finalisation_blocks_after_declined_job(finalisation_case):
    case = finalisation_case
    previous = case.state.data["jobs"][0]
    previous["outcome"] = "declined"
    previous["steps"][0]["outcome"] = "declined"
    assert_finalisation_rejected(case, ValueError, "Previous Job has declined outcome")
    case.transition_resolver.assert_not_called()


def test_decline_cannot_leave_an_executed_suffix(state_update_case):
    case = state_update_case
    data = case.staged.state_data.model_dump(mode="json")
    data["jobs"][1]["steps"][2].update(
        status="completed", step_run_id=str(uuid4()),
    )
    state_data = StateData.model_validate(data)
    case.state.data = state_data.model_dump(mode="json")
    case.staged = replace(case.staged, state_data=state_data)
    set_state_update_result(case, "completed", "declined", "$declined")
    assert_state_update_rejected(case, ValueError, "Cannot decline after executed step")


@pytest.mark.parametrize(
    "complete_finalisation_case",
    ["unsupported_service", "rejected"],
    indirect=True,
    ids=["specific_business_reason", "legacy_pinned_workflow"],
)
def test_terminal_decline_preserves_original_step_outcome(complete_finalisation_case):
    # "rejected" is only a historical pinned Workflow key in this test.
    # New approval definitions use "declined".
    case = complete_finalisation_case
    outcome = case.decline_outcome
    original_definition = deepcopy(case.workflow_record.definition)
    before = StateData.model_validate(case.state.data)
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome=outcome, outputs={"approval": case.approval},
    )
    case.transition_resolver.return_value = "$declined"

    finalised = case.repository.finalise_step_run(**case.finalisation_kwargs)
    job = finalised.state_data.jobs[1]

    assert job.status == "completed"
    assert job.outcome == "declined"
    assert job.steps[0].status == "completed"
    assert job.steps[0].outcome == outcome
    assert case.run.status == "completed"
    assert case.run.outcome == outcome
    assert case.run.error_json is None
    assert job.steps[1].status == "idle"
    assert job.steps[1].step_run_id is None
    assert finalised.state_data.ticket == before.ticket
    assert finalised.state_data.jobs[0] == before.jobs[0]
    assert finalised.state_version == 7
    assert len(case.created_outputs) == 1
    assert case.created_outputs[0].produced_by_step_run_id == case.run.id
    assert finalised.state_data.outputs["approval"] == case.created_outputs[0].id
    assert case.workflow_record.definition == original_definition
    case.transition_resolver.assert_called_once_with(case.workflow, "validate_request", outcome)
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# ErrorData integration: reject invalid diagnostics before database access.


@pytest.mark.parametrize(
    "status, error_kwargs, error_type, message",
    [
        ("failed", {}, ValueError, "Failed steps require ErrorData"),
        ("failed", {"error": {"code": "handler_error", "message": "Handler error."}},
         TypeError, "error must be ErrorData"),
        ("failed", {"error": ErrorData(code="handler_error", message="Handler error.")
                    .model_copy(update={"code": "API_TIMEOUT"})},
         ValueError, "code"),
        ("failed", {"error": ErrorData(code="handler_error", message="Handler error.")
                    .model_copy(update={"message": "   "})},
         ValueError, "message"),
        ("completed", {"error": ErrorData(code="handler_error", message="Handler error.")},
         ValueError, "ErrorData is only allowed"),
        ("waiting", {"error": ErrorData(code="handler_error", message="Handler error.")},
         ValueError, "ErrorData is only allowed"),
    ],
    ids=["missing", "raw_dict", "invalid_code", "blank_message", "completed", "waiting"],
)
def test_finalise_rejects_invalid_error_data(
    complete_finalisation_case, monkeypatch, status, error_kwargs, error_type, message,
):
    case = complete_finalisation_case
    before = deepcopy(case.state.data)
    version = case.state.version
    run_before = {
        field: deepcopy(getattr(case.run, field))
        for field in ("status", "outcome", "started_at", "ended_at", "error_json")
    }
    output_stage = Mock()
    state_stage = Mock()
    monkeypatch.setattr(JobOutputRepository, "stage_outputs", output_stage)
    monkeypatch.setattr(case.repository, "_stage_state_update", state_stage)
    case.finalisation_kwargs.update(
        result=StepResult(status=status), **error_kwargs,
    )

    with pytest.raises(error_type, match=message):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert case.state.data == before
    assert case.state.version == version
    assert {field: getattr(case.run, field) for field in run_before} == run_before
    case.session.scalar.assert_not_called()
    case.session.get.assert_not_called()
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    case.transition_resolver.assert_not_called()
    output_stage.assert_not_called()
    state_stage.assert_not_called()


def test_failed_finalisation_persists_independent_error_data(complete_finalisation_case):
    case = complete_finalisation_case
    error = ErrorData(code="handler_error", message="  Handler execution failed.  ")
    expected = {"code": "handler_error", "message": "Handler execution failed."}
    before = StateData.model_validate(case.state.data)
    case.finalisation_kwargs.update(result=StepResult(status="failed"), error=error)

    finalised = case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert case.run.status == "failed"
    assert case.run.ended_at == case.finalised_at
    assert case.run.outcome is None
    assert case.run.error_json == expected
    assert ErrorData.model_validate(case.run.error_json) == error
    assert finalised.state_version == 7
    assert finalised.state_data.ticket == before.ticket
    assert finalised.state_data.jobs[0] == before.jobs[0]
    assert finalised.state_data.jobs[1].status == "failed"
    assert finalised.state_data.jobs[1].outcome is None
    assert finalised.state_data.jobs[1].steps[0].status == "failed"
    assert finalised.state_data.outputs == before.outputs
    assert case.attempt.status == "running"  # Manager owns attempt finalisation.
    assert case.attempt.ended_at is None
    assert case.created_outputs == []
    error.message = "Changed after finalisation."
    assert case.run.error_json == expected
    case.session.add_all.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# ExecutionBlock enforcement. These are mocked Session tests: the SQL
# expression is compiled for PostgreSQL, but actual JSONB values and row
# locks must also be tested against a migrated PostgreSQL database.


def assert_ticket_guard_query(case):
    query = case.session.scalar.call_args_list[0].args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled).upper()
    assert "NEATJOY.TICKETS.EXECUTION_BLOCK IS NOT NULL" in sql
    assert "WHERE NEATJOY.TICKETS.ID =" in sql
    assert "FOR UPDATE" in sql
    assert list(compiled.params.values()) == [case.kwargs["ticket_id"]]


def prepare_blocked_ticket(case, state_condition):
    # The database returns True for any non-SQL-NULL execution_block,
    # including an empty/malformed JSON object. The repository must not
    # inspect or validate its contents to decide whether to block.
    if state_condition == "invalid":
        case.state.data = {"invalid": True}
    next_row = None if state_condition == "missing" else case.state
    case.session.scalar.side_effect = [True, next_row]


@pytest.mark.parametrize("state_condition", ["valid", "invalid", "missing"])
def test_start_blocks_before_reading_state(repository_case, state_condition):
    case = repository_case
    prepare_blocked_ticket(case, state_condition)

    assert_rejected(case, ValueError, "Ticket execution is blocked")

    # No State, attempt, Workflow or routing reads are allowed after the
    # Ticket guard; the block does not depend on State being valid.
    assert_ticket_guard_query(case)
    case.session.scalar.assert_called_once()
    case.session.get.assert_not_called()
    case.session.add_all.assert_not_called()
    case.selector.assert_not_called()


@pytest.mark.parametrize("state_condition", ["valid", "invalid", "missing"])
@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_finalise_blocks_before_reading_state(
    complete_finalisation_case, monkeypatch, state_condition, status,
):
    case = complete_finalisation_case
    prepare_blocked_ticket(case, state_condition)
    case.finalisation_kwargs.update(
        result=StepResult(
            status=status,
            outcome="valid" if status == "completed" else None,
            outputs={"approval": case.approval} if status == "completed" else {},
        ),
        error=(
            ErrorData(code="handler_error", message="Handler execution failed.")
            if status == "failed" else None
        ),
    )
    state_before = deepcopy(case.state.data)
    version_before = case.state.version
    run_fields = ("status", "outcome", "started_at", "ended_at", "error_json")
    run_before = {field: deepcopy(getattr(case.run, field)) for field in run_fields}
    attempt_before = deepcopy(vars(case.attempt))

    output_stage = Mock()
    state_stage = Mock()
    monkeypatch.setattr(JobOutputRepository, "stage_outputs", output_stage)
    monkeypatch.setattr(case.repository, "_stage_state_update", state_stage)

    with pytest.raises(ValueError, match="Ticket execution is blocked"):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    assert_ticket_guard_query(case)
    case.session.scalar.assert_called_once()
    case.session.get.assert_not_called()
    case.transition_resolver.assert_not_called()
    output_stage.assert_not_called()
    state_stage.assert_not_called()

    assert case.state.data == state_before
    assert case.state.version == version_before
    assert {field: getattr(case.run, field) for field in run_fields} == run_before
    assert vars(case.attempt) == attempt_before
    assert case.created_outputs == []
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


def test_finalisation_missing_ticket(finalisation_case):
    case = finalisation_case
    # A missing row returns None, which is distinct from False for an
    # existing Ticket with SQL NULL execution_block.
    case.session.scalar.side_effect = [None]

    assert_finalisation_rejected(case, LookupError, "Ticket not found")

    assert_ticket_guard_query(case)
    case.session.scalar.assert_called_once()
    case.session.get.assert_not_called()
    case.transition_resolver.assert_not_called()


# ExecutionPurpose enforcement. The Ticket is unblocked and the attempt
# otherwise has valid ownership, status and lease. Even then, only the
# execution purpose permits the normal StepRun operations.


def assert_locked_attempt_query(case):
    assert case.session.scalar.call_count == 3
    assert_ticket_guard_query(case)
    query = case.session.scalar.call_args_list[2].args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled).upper()
    assert "NEATJOY.JOB_ATTEMPTS.PURPOSE" in sql
    assert "WHERE NEATJOY.JOB_ATTEMPTS.ID =" in sql
    assert "FOR UPDATE" in sql
    assert list(compiled.params.values()) == [case.kwargs["job_attempt_id"]]
    assert query.get_execution_options().get("populate_existing") is True


@pytest.mark.parametrize(
    "purpose", ["reconciliation", None, "unexpected"],
    ids=["reconciliation", "null", "unknown"],
)
def test_start_rejects_non_execution_purpose(repository_case, purpose):
    case = repository_case
    # NULL/unknown values simulate invalid records or mocks. PostgreSQL's
    # new NOT NULL and CHECK constraints normally prevent these values.
    case.attempt.purpose = purpose
    attempt_before = deepcopy(vars(case.attempt))
    assert_rejected(case, ValueError, "JobAttempt purpose is not execution")

    assert_locked_attempt_query(case)
    assert vars(case.attempt) == attempt_before
    case.session.get.assert_not_called()
    case.session.add_all.assert_not_called()
    case.selector.assert_not_called()


@pytest.mark.parametrize(
    "purpose", ["reconciliation", None, "unexpected"],
    ids=["reconciliation", "null", "unknown"],
)
@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_finalise_rejects_non_execution_purpose(
    complete_finalisation_case, monkeypatch, purpose, status,
):
    case = complete_finalisation_case
    # Simulate an inconsistent running StepRun belonging to an attempt
    # with the wrong purpose; normal start itself would reject this.
    case.attempt.purpose = purpose
    case.finalisation_kwargs.update(
        result=StepResult(
            status=status,
            outcome="valid" if status == "completed" else None,
            outputs={"approval": case.approval} if status == "completed" else {},
        ),
        error=(
            ErrorData(code="handler_error", message="Handler execution failed.")
            if status == "failed" else None
        ),
    )
    state_before = deepcopy(case.state.data)
    version_before = case.state.version
    run_fields = ("status", "outcome", "started_at", "ended_at", "error_json")
    run_before = {field: deepcopy(getattr(case.run, field)) for field in run_fields}
    attempt_before = deepcopy(vars(case.attempt))

    output_stage = Mock()
    state_stage = Mock()
    monkeypatch.setattr(JobOutputRepository, "stage_outputs", output_stage)
    monkeypatch.setattr(case.repository, "_stage_state_update", state_stage)

    with pytest.raises(ValueError, match="JobAttempt purpose is not execution"):
        case.repository.finalise_step_run(**case.finalisation_kwargs)

    # Stop at the locked JobAttempt: no StepRun/Workflow reads, routing,
    # output publication, or progress updates can take place.
    assert_locked_attempt_query(case)
    case.session.get.assert_not_called()
    case.transition_resolver.assert_not_called()
    output_stage.assert_not_called()
    state_stage.assert_not_called()
    assert case.state.data == state_before
    assert case.state.version == version_before
    assert {field: getattr(case.run, field) for field in run_fields} == run_before
    assert vars(case.attempt) == attempt_before
    assert case.created_outputs == []
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Step retry staging uses an explicit new ID and the original operation key.
# The caller holds all recovery locks and has flushed the replacement Attempt.


@pytest.fixture
def retry_step_case(repository_case):
    from backend_core.repositories.job_attempt import ClaimedJobAttempt
    case = repository_case
    job_id = case.kwargs["job_id"]
    case.source = StepRun(
        id=uuid4(), job_attempt_id=case.attempt.id, step_key="validate_request",
        status="failed", outcome=None, operation_key=f"{job_id}:validate_request",
        started_at=case.now - timedelta(seconds=60), ended_at=case.now - timedelta(seconds=30),
        error_json={"code": "lease_expired", "message": "Expired."},
    )
    case.state.data["jobs"][1]["steps"][0].update(status="running", step_run_id=str(case.source.id))
    claim = ClaimedJobAttempt(
        uuid4(), job_id, 2, uuid4(), case.now + timedelta(seconds=60), case.state.version,
        StateData.model_validate(case.state.data),
    )
    case.retry_args = dict(state=case.state, source=case.source, claim=claim,
                           step_run_id=uuid4(), started_at=case.now)
    return case


def test_stage_retried_step_run_preserves_source_and_output_selections(retry_step_case):
    case = retry_step_case
    before = StateData.model_validate(case.state.data)
    original = {column.key: deepcopy(getattr(case.source, column.key)) for column in StepRun.__table__.columns}
    result = case.repository.stage_retried_step_run(**case.retry_args)
    target = case.created_runs[0]
    assert len(case.created_runs) == 1
    assert target.id == result.step_run_id == case.retry_args["step_run_id"]
    assert target.job_attempt_id == case.retry_args["claim"].job_attempt_id
    assert target.operation_key == case.source.operation_key == result.operation_key
    assert target.step_key == case.source.step_key
    assert target.started_at == case.now
    assert target.status == "running" and target.outcome is target.ended_at is target.error_json is None
    expected = before.model_dump(mode="json")
    expected["jobs"][1]["steps"][0]["step_run_id"] = str(target.id)
    assert StateData.model_validate(case.state.data) == result.state_data == StateData.model_validate(expected)
    assert result.state_version == case.state.version == 6
    assert case.retry_args["claim"].state_data == before
    assert {column.key: getattr(case.source, column.key) for column in StepRun.__table__.columns} == original
    case.session.scalar.assert_not_called()
    case.session.get.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


@pytest.mark.parametrize("purpose", ["execution", "reconciliation"])
@pytest.mark.parametrize("problem,error,message", [
    ("wrong_purpose", ValueError, "purpose claim"),
    ("no_transaction", RuntimeError, "active transaction"),
    ("bad_id", TypeError, "step_run_id must be a UUID"),
    ("stale_version", ValueError, "snapshot mismatch"),
    ("changed_state", ValueError, "snapshot mismatch"),
    ("closed_ticket", ValueError, "in-progress Ticket"),
    ("wrong_job", ValueError, "running Job"),
    ("idle_job", ValueError, "running Job"),
    ("wrong_step", ValueError, "selected running Step"),
    ("wrong_source_id", ValueError, "selected running Step"),
    ("source_completed", ValueError, "Invalid source StepRun"),
    ("source_unended", ValueError, "Invalid source StepRun"),
    ("source_outcome", ValueError, "Invalid source StepRun"),
    ("operation_key", ValueError, "Invalid source StepRun"),
    ("same_attempt", ValueError, "Invalid source StepRun"),
    ("same_run", ValueError, "Invalid source StepRun"),
    ("start_before_source", ValueError, "Invalid source StepRun"),
    ("expired", ValueError, "Invalid source StepRun"),
    ("previous_selected_id", ValueError, "fresh StepRun ID"),
])
def test_stage_interrupted_step_run_rejects_invalid_local_conditions(retry_step_case, problem, error, message, purpose):
    case = retry_step_case
    args = case.retry_args
    source = case.source
    args["claim"] = replace(args["claim"], purpose=purpose)
    if problem == "wrong_purpose":
        args["claim"] = replace(args["claim"], purpose=("execution" if purpose == "reconciliation" else "reconciliation"))
    elif problem == "no_transaction":
        case.session.in_transaction.return_value = False
    elif problem == "bad_id":
        args["step_run_id"] = "invalid"
    elif problem == "stale_version":
        case.state.version += 1
    elif problem == "changed_state":
        case.state.data["outputs"]["extra"] = str(uuid4())
    elif problem in ("closed_ticket", "idle_job"):
        if problem == "closed_ticket":
            case.state.data["ticket"].update(status="closed", closure_reason="cancelled")
        else:
            case.state.data["jobs"][1]["status"] = "idle"
        args["claim"] = replace(args["claim"], state_data=StateData.model_validate(case.state.data))
    elif problem == "wrong_job":
        args["claim"] = replace(args["claim"], job_id=uuid4())
    elif problem == "wrong_step":
        source.step_key = "generate_quote"
    elif problem == "wrong_source_id":
        source.id = uuid4()
    elif problem == "source_completed":
        source.status = "completed"
    elif problem == "source_unended":
        source.ended_at = None
    elif problem == "source_outcome":
        source.outcome = "valid"
    elif problem == "operation_key":
        source.operation_key = "unrelated"
    elif problem == "same_attempt":
        args["claim"] = replace(args["claim"], job_attempt_id=source.job_attempt_id)
    elif problem == "same_run":
        args["step_run_id"] = source.id
    elif problem == "start_before_source":
        args["started_at"] = source.ended_at - timedelta(seconds=1)
    elif problem == "expired":
        args["started_at"] = args["claim"].lease_expires_at
    else:
        args["step_run_id"] = args["claim"].state_data.jobs[0].steps[0].step_run_id
    before = deepcopy(vars(case.state))
    with pytest.raises(error, match=message):
        stage = (case.repository.stage_retried_step_run if purpose == "execution"
                 else case.repository.stage_reconciliation_step_run)
        stage(**args)
    assert vars(case.state) == before
    assert case.created_runs == []
    for method in ("add", "flush", "commit", "rollback"):
        getattr(case.session, method).assert_not_called()


def test_retried_step_run_accepts_normal_finalisation(retry_step_case):
    case = retry_step_case
    args = case.retry_args
    claim = args["claim"]
    started = case.repository.stage_retried_step_run(**args)
    target = case.created_runs[0]
    old_source = deepcopy(case.source.error_json)
    case.session.reset_mock()
    attempt = SimpleNamespace(id=claim.job_attempt_id, job_id=claim.job_id, status="running",
                              purpose="execution", ended_at=None, lease_token=claim.lease_token,
                              lease_expires_at=claim.lease_expires_at)
    case.session.scalar.side_effect = [False, case.state, attempt, target, case.now + timedelta(seconds=1)]
    case.session.get.side_effect = [case.job_record, case.workflow_record]
    result = case.repository.finalise_step_run(
        ticket_id=case.kwargs["ticket_id"], job_id=claim.job_id, job_attempt_id=claim.job_attempt_id,
        lease_token=claim.lease_token, expected_state_version=started.state_version,
        step_run_id=started.step_run_id, result=StepResult(status="completed"),
        resolve_transition=Mock(return_value="generate_quote"),
    )
    assert result.state_version == 7
    assert target.status == "completed" and case.source.status == "failed"
    assert result.state_data.jobs[1].steps[0].step_run_id == target.id
    assert result.state_data.jobs[1].steps[1].status == "idle"
    assert case.source.error_json == old_source
    case.session.commit.assert_not_called()


def test_stage_reconciliation_step_run_preserves_state_selection(retry_step_case):
    case = retry_step_case
    args = case.retry_args
    args["claim"] = replace(args["claim"], purpose="reconciliation")
    before = deepcopy(vars(case.state))
    source_before = {column.key: deepcopy(getattr(case.source, column.key))
                     for column in StepRun.__table__.columns}
    result = case.repository.stage_reconciliation_step_run(**args)
    target = case.created_runs[0]
    assert target.id == result.step_run_id == args["step_run_id"]
    assert target.id != case.source.id
    assert target.job_attempt_id == args["claim"].job_attempt_id
    assert target.operation_key == case.source.operation_key == result.operation_key
    assert target.step_key == case.source.step_key and target.started_at == case.now
    assert target.status == "running"
    assert target.ended_at is target.outcome is target.error_json is None
    assert result.state_version == case.state.version == before["version"]
    assert result.state_data == StateData.model_validate(before["data"])
    assert result.state_data.jobs[1].steps[0].step_run_id == case.source.id
    assert vars(case.state) == before
    assert {column.key: getattr(case.source, column.key) for column in StepRun.__table__.columns} == source_before
    case.session.scalar.assert_not_called()
    case.session.get.assert_not_called()
    case.session.flush.assert_called_once_with()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
