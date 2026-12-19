
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.state import StateData


# Test data

@pytest.fixture
def state_data():
    return {
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "open",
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

    assert state.ticket.status == "open"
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
