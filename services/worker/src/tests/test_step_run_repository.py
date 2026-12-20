from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from backend_core.repositories.step_run import StepRunRepository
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
                "status": "open",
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
    session.scalar.side_effect = [
        ticket_id, state, attempt, now,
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

    reads = [case.kwargs["ticket_id"], case.state, case.attempt, case.now]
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
        case.kwargs["ticket_id"], case.state, case.attempt,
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
    "result_status, expected_status, error_json",
    [
        ("completed", "completed", None),
        ("waiting", "yielded", None),
        ("failed", "failed", {"code": "API_TIMEOUT", "retryable": True}),
    ],
)
def test_stage_step_run_result(
    finalisation_case, result_status, expected_status, error_json,
):
    case = finalisation_case
    original_data = deepcopy(case.state.data)
    case.finalisation_kwargs.update(
        result=StepResult(status=result_status), error_json=error_json,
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
    assert case.run.error_json == error_json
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
    for query_call in case.session.scalar.call_args_list[:4]:
        sql = str(query_call.args[0].compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE" in sql.upper()
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 13: A business rejection is a completed StepRun, not a failure.

def test_stage_business_rejection(repository_case):
    case = repository_case
    definition = case.workflow.model_dump(mode="json")
    definition["steps"][0]["transitions"] = {
        "valid": "generate_quote", "rejected": "$declined",
    }
    case.workflow = WorkflowDefinition.model_validate(definition)
    case.workflow_record.definition = definition
    case.kwargs["step"] = case.workflow.steps[0]
    case = prepare_finalisation_case(case)
    case.transition_resolver.return_value = "$declined"
    case.finalisation_kwargs["result"] = StepResult(
        status="completed", outcome="rejected",
    )

    staged = case.repository._stage_step_run_finalisation(
        **case.finalisation_kwargs,
    )
    assert case.run.status == "completed"
    assert case.run.outcome == "rejected"
    assert staged.target == "$declined"
    case.transition_resolver.assert_called_once_with(
        WorkflowDefinition.model_validate(definition),
        "validate_request", "rejected",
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
            case.kwargs["ticket_id"], case.state, case.attempt, None,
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
    "result, error_json, message",
    [
        (StepResult(status="completed"), {"code": "API_TIMEOUT"}, "error_json is only allowed"),
        (StepResult(status="failed", outputs={"quote": 1}), None, "Failed steps cannot produce outputs"),
        (StepResult(status="waiting").model_copy(update={"outcome": "approved"}), None, "Outcome is only allowed"),
    ],
)
def test_invalid_finalisation_result(finalisation_case, result, error_json, message):
    case = finalisation_case
    case.finalisation_kwargs.update(result=result, error_json=error_json)
    assert_finalisation_rejected(case, ValueError, message)
    case.session.scalar.assert_not_called()
