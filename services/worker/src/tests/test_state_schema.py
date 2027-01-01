
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from backend_core.schemas import state as state_schema
from backend_core.schemas.state import StateData
from backend_core.schemas.statuses import (
    ApprovalStatus,
    ExecutionStatus,
    JobStatus,
    ProgressStatus,
    StepStatus,
    TicketClosureReason,
    TicketStatus,
)
from schemas import JobResult


# Test data

@pytest.fixture
def state_data():
    return {
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "in_progress",
        },
        "jobs": [
            {
                "id": str(uuid4()),
                "workflow_id": str(uuid4()),
                "job_context_id": str(uuid4()),
                "status": "waiting",
                "steps": [
                    {
                        "key": "assess_condition",
                        "status": "completed",
                        "step_run_id": str(uuid4()),
                        "outcome": "regular",
                    },
                    {
                        "key": "owner_review",
                        "status": "skipped",
                    },
                    {
                        "key": "generate_quote",
                        "status": "completed",
                        "step_run_id": str(uuid4()),
                    },
                    {
                        "key": "customer_approval",
                        "status": "waiting",
                        "step_run_id": str(uuid4()),
                    },
                ],
            },
        ],
        "outputs": {
            "quote": str(uuid4()),
            "approval": str(uuid4()),
        },
    }


# Positive tests

def test_valid_waiting_state(state_data):
    state = StateData.model_validate(state_data)
    job = state.jobs[0]

    assert state.ticket.status == "in_progress"
    assert state.ticket.closure_reason is None
    assert job.status == "waiting"
    assert job.steps[0].outcome == "regular"
    assert job.steps[1].status == "skipped"
    assert job.steps[1].step_run_id is None
    assert job.steps[3].status == "waiting"
    assert job.steps[3].outcome is None

    assert isinstance(state.ticket.id, UUID)

    assert state.outputs["quote"] == UUID(
        state_data["outputs"]["quote"]
    )


def test_valid_initial_state(state_data):
    state_data["ticket"]["status"] = "open"
    job = state_data["jobs"][0]

    job["status"] = "idle"
    job["job_context_id"] = None

    for step in job["steps"]:
        step.update(
            status="idle",
            step_run_id=None,
            outcome=None,
        )

    state_data["outputs"] = {}

    state = StateData.model_validate(state_data)

    assert state.ticket.status == "open"
    assert state.jobs[0].status == "idle"
    assert state.jobs[0].job_context_id is None

    assert all(
        step.status == "idle"
        for step in state.jobs[0].steps
    )

    assert state.outputs == {}


def test_json_round_trip(state_data):
    state = StateData.model_validate(state_data)

    data = state.model_dump(mode="json")

    assert isinstance(data["ticket"]["id"], str)
    assert isinstance(data["outputs"]["quote"], str)

    assert StateData.model_validate(data) == state


# Negative tests

@pytest.mark.parametrize(
    "status, has_run_id, outcome, error",
    [
        (
            "waiting", True, "approved",
            "Outcome is only allowed",
        ),
        (
            "failed", True, "approved",
            "Outcome is only allowed",
        ),
        (
            "idle", True, None,
            "Idle or skipped steps",
        ),
        (
            "skipped", True, None,
            "Idle or skipped steps",
        ),
        (
            "running", False, None,
            "Executed steps must have",
        ),
        (
            "waiting", False, None,
            "Executed steps must have",
        ),
        (
            "completed", False, None,
            "Executed steps must have",
        ),
        (
            "failed", False, None,
            "Executed steps must have",
        ),
    ],
    ids=[
        "waiting_with_outcome",
        "failed_with_outcome",
        "idle_with_run_id",
        "skipped_with_run_id",
        "running_without_run_id",
        "waiting_without_run_id",
        "completed_without_run_id",
        "failed_without_run_id",
    ],
)
def test_invalid_step_progress(
    state_data,
    status,
    has_run_id,
    outcome,
    error,
):
    step = state_data["jobs"][0]["steps"][-1]

    step.update(
        status=status,
        step_run_id=str(uuid4()) if has_run_id else None,
        outcome=outcome,
    )

    with pytest.raises(ValidationError, match=error):
        StateData.model_validate(state_data)


def test_invalid_output_id(state_data):
    state_data["outputs"]["quote"] = "OUT1"

    with pytest.raises(ValidationError, match="UUID"):
        StateData.model_validate(state_data)


def test_duplicate_step_key(state_data):
    steps = state_data["jobs"][0]["steps"]

    steps.append(deepcopy(steps[0]))

    with pytest.raises(
        ValidationError,
        match="Duplicate step key",
    ):
        StateData.model_validate(state_data)


def test_duplicate_job_id(state_data):
    jobs = state_data["jobs"]

    jobs.append(deepcopy(jobs[0]))

    with pytest.raises(
        ValidationError,
        match="Duplicate job ID",
    ):
        StateData.model_validate(state_data)


def test_expected_output_not_allowed(state_data):
    state_data["jobs"][0]["steps"][0][
        "expected_output"
    ] = "assessment"

    with pytest.raises(
        ValidationError,
        match="Extra inputs are not permitted",
    ):
        StateData.model_validate(state_data)


def test_empty_jobs(state_data):
    state_data["jobs"] = []

    with pytest.raises(
        ValidationError,
        match="at least 1 item",
    ):
        StateData.model_validate(state_data)


def test_empty_steps(state_data):
    state_data["jobs"][0]["steps"] = []

    with pytest.raises(
        ValidationError,
        match="at least 1 item",
    ):
        StateData.model_validate(state_data)


# Shared status vocabulary

@pytest.mark.parametrize(
    "contract, allowed, invalid",
    [
        (
            TicketStatus,
            ("open", "in_progress", "closed"),
            ("running", "waiting", "completed", "declined", "failed"),
        ),
        (
            ProgressStatus,
            ("idle", "running", "waiting", "completed", "failed"),
            ("open", "declined", "skipped", "yielded"),
        ),
        (
            JobStatus,
            ("idle", "running", "waiting", "completed", "failed"),
            ("open", "declined", "skipped", "yielded", "recovery_required"),
        ),
        (
            StepStatus,
            ("idle", "running", "waiting", "completed", "failed", "skipped"),
            ("open", "declined", "yielded", "recovery_required"),
        ),
        (
            ExecutionStatus,
            ("running", "completed", "yielded", "failed"),
            ("idle", "waiting", "skipped", "interrupted", "declined"),
        ),
        (
            ApprovalStatus,
            ("pending", "approved", "declined"),
            ("running", "failed", "completed", "rejected"),
        ),
        (
            TicketClosureReason,
            ("completed", "declined", "cancelled", "unable_to_complete"),
            ("open", "in_progress", "closed", "failed", "rejected"),
        ),
    ],
    ids=["ticket", "progress", "job", "step", "execution", "approval", "closure_reason"],
)
def test_shared_status_vocabulary(contract, allowed, invalid):
    adapter = TypeAdapter(contract)

    for status in allowed:
        assert adapter.validate_python(status, strict=True) == status

    for status in invalid + ("unknown_status",):
        with pytest.raises(ValidationError):
            adapter.validate_python(status, strict=True)

    # Ensure the contract contains exactly the specified vocabulary.
    assert set(adapter.json_schema()["enum"]) == set(allowed)


def test_state_statuses_use_shared_definitions():
    # Existing imports continue to work, with no duplicate definitions.
    assert state_schema.TicketStatus is TicketStatus
    assert state_schema.JobStatus is JobStatus
    assert state_schema.StepStatus is StepStatus


@pytest.mark.parametrize(
    "status",
    ["completed", "waiting", "failed", "recovery_required"],
)
def test_job_result_status_contract(state_data, status):
    state = StateData.model_validate(state_data)
    # Recovery-required is a runtime disposition, not a persisted Job status.
    job_data = state.jobs[0].model_dump(mode="json")
    job_data["status"] = (
        status if status != "recovery_required" else "running"
    )
    job = state_schema.JobProgress.model_validate(job_data)

    result = JobResult(state_version=3, status=status, job=job)

    assert result.status == status
    assert result.state_version == 3
    assert result.job == job
    assert JobResult.model_validate(result.model_dump(mode="json")) == result


@pytest.mark.parametrize("version", [0, -1, None])
def test_job_result_requires_a_positive_state_version(state_data, version):
    job = StateData.model_validate(state_data).jobs[0]
    with pytest.raises(ValidationError, match="state_version"):
        JobResult(state_version=version, status="recovery_required", job=job)


def test_job_result_does_not_accept_execution_history_status(state_data):
    state = StateData.model_validate(state_data)

    with pytest.raises(ValidationError, match="status"):
        JobResult(state_version=3, status="yielded", job=state.jobs[0])


# Ticket closure and Job business outcome

@pytest.mark.parametrize(
    "reason",
    ["completed", "declined", "cancelled", "unable_to_complete"],
)
def test_closed_ticket_requires_and_preserves_closure_reason(state_data, reason):
    state_data["ticket"].update(status="closed", closure_reason=reason)
    state = StateData.model_validate(state_data)

    assert state.ticket.closure_reason == reason
    assert StateData.model_validate(state.model_dump(mode="json")) == state


def test_closed_ticket_without_reason(state_data):
    state_data["ticket"]["status"] = "closed"

    with pytest.raises(ValidationError, match="Closed tickets must have"):
        StateData.model_validate(state_data)


@pytest.mark.parametrize("status", ["open", "in_progress"])
def test_active_ticket_cannot_have_closure_reason(state_data, status):
    state_data["ticket"].update(status=status, closure_reason="cancelled")

    with pytest.raises(ValidationError, match="only allowed for closed tickets"):
        StateData.model_validate(state_data)


@pytest.mark.parametrize("status", ["completed", "declined", "failed"])
def test_old_ticket_status_not_accepted(state_data, status):
    state_data["ticket"]["status"] = status

    with pytest.raises(ValidationError, match="status"):
        StateData.model_validate(state_data)


def test_completed_job_can_have_declined_outcome(state_data):
    # Customer decision is a business outcome, not a failed Job.
    state_data["ticket"].update(status="closed", closure_reason="declined")
    job = state_data["jobs"][0]
    job.update(status="completed", outcome="declined")
    job["steps"][-1].update(status="completed", outcome="declined")

    state = StateData.model_validate(state_data)
    result = JobResult(state_version=3, status="completed", job=state.jobs[0])

    assert state.ticket.closure_reason == "declined"
    assert result.job.status == "completed"
    assert result.job.outcome == "declined"
    assert result.job.steps[-1].outcome == "declined"
    assert StateData.model_validate(state.model_dump(mode="json")) == state
    assert JobResult.model_validate(result.model_dump(mode="json")) == result


@pytest.mark.parametrize("status", ["idle", "running", "waiting", "failed"])
def test_only_completed_job_can_have_outcome(state_data, status):
    state_data["jobs"][0].update(status=status, outcome="declined")

    with pytest.raises(ValidationError, match="Outcome is only allowed for completed jobs"):
        StateData.model_validate(state_data)


def test_old_declined_job_status_not_accepted(state_data):
    state_data["jobs"][0]["status"] = "declined"

    with pytest.raises(ValidationError, match="status"):
        StateData.model_validate(state_data)


def test_old_declined_job_result_status_not_accepted(state_data):
    state = StateData.model_validate(state_data)

    with pytest.raises(ValidationError, match="status"):
        JobResult(state_version=3, status="declined", job=state.jobs[0])


def test_job_result_cannot_disagree_with_job_progress(state_data):
    state = StateData.model_validate(state_data)

    with pytest.raises(ValidationError, match="must match the Job progress status"):
        JobResult(state_version=3, status="completed", job=state.jobs[0])
