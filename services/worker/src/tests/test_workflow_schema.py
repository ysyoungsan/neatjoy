
import pytest
from pydantic import ValidationError

from backend_core.schemas.statuses import StepResultStatus
from backend_core.schemas.workflow import StepResult, WorkflowDefinition


# Positive test

def test_valid_workflow():
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "assess_condition",
                "type": "agent",
                "handler": "assess_condition",
                "transitions": {
                    "regular": "generate_quote",
                    "requires_review": "owner_review",
                },
            },
            {
                "key": "owner_review",
                "type": "approval",
                "handler": "request_owner_approval",
                "transitions": {
                    "approved": "generate_quote",
                    "declined": "$declined",
                },
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    }

    definition = WorkflowDefinition.model_validate(data)

    assert len(definition.steps) == 3
    assert definition.steps[1].transitions["declined"] == "$declined"


# Negative tests

@pytest.mark.parametrize(
    "changes, error",
    [
        # 1. Unknown destination
        (
            {"next": "unknown_step"},
            "unknown destination",
        ),

        # 2. Self-referencing transition
        (
            {"next": "step_a"},
            "destination must point forward",
        ),

        # 3. Conflicting next and transitions
        (
            {
                "next": "step_b",
                "transitions": {"approved": "$next"},
            },
            "mutually exclusive",
        ),

        # 4. Unreachable step
        (
            {"next": "$declined"},
            "unreachable steps",
        ),

        # 5. Unsupported step type
        (
            {"type": "unknown"},
            "type",
        ),

        # 6. Duplicate step key
        (
            {"key": "step_b"},
            "Duplicate step key",
        ),
    ],
    ids=[
        "unknown_destination",
        "self_transition",
        "conflicting_transitions",
        "unreachable_step",
        "invalid_step_type",
        "duplicate_step_key",
    ],
)
def test_invalid_workflow(changes, error):
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "step_a",
                "type": "function",
                "handler": "handler_a",
                **changes,
            },
            {
                "key": "step_b",
                "type": "function",
                "handler": "handler_b",
            },
        ],
    }

    with pytest.raises(ValidationError, match=error):
        WorkflowDefinition.model_validate(data)


# Explicit successful completion

def test_early_completion():
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "check_request",
                "type": "function",
                "handler": "check_request",
                "transitions": {
                    "already_processed": "$completed",
                    "requires_processing": "process_request",
                },
            },
            {
                "key": "process_request",
                "type": "function",
                "handler": "process_request",
            },
        ],
    }

    definition = WorkflowDefinition.model_validate(data)

    assert definition.steps[0].transitions[
        "already_processed"
    ] == "$completed"


def test_explicit_completion():
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "process_request",
                "type": "function",
                "handler": "process_request",
                "next": "$completed",
            },
        ],
    }

    definition = WorkflowDefinition.model_validate(data)

    assert definition.steps[0].next == "$completed"


def test_unreachable_step_after_completion():
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "step_a",
                "type": "function",
                "handler": "handler_a",
                "next": "$completed",
            },
            {
                "key": "step_b",
                "type": "function",
                "handler": "handler_b",
            },
        ],
    }

    with pytest.raises(
        ValidationError,
        match="unreachable steps",
    ):
        WorkflowDefinition.model_validate(data)



# Handler result status contract

@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_valid_step_result_status(status):
    result = StepResult(status=status)

    assert result.status == status
    assert StepResult.model_validate(result.model_dump(mode="json")) == result


@pytest.mark.parametrize(
    "status",
    ["idle", "running", "yielded", "declined", "interrupted", "recovery_required"],
)
def test_invalid_step_result_status(status):
    with pytest.raises(ValidationError, match="status"):
        StepResult(status=status)


def test_step_result_uses_shared_status_definition():
    assert StepResult.model_fields["status"].annotation == StepResultStatus


def test_completed_step_can_have_declined_outcome():
    result = StepResult(status="completed", outcome="declined")

    assert result.status == "completed"
    assert result.outcome == "declined"


def test_existing_workflow_outcomes_are_not_silently_rewritten():
    # Historical, pinned schema-v2 definitions must retain their exact
    # routing keys until an explicit compatibility/migration plan exists.
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "customer_approval",
                "type": "approval",
                "handler": "request_customer_approval",
                "transitions": {
                    "approved": "$completed",
                    "rejected": "$declined",
                },
            },
        ],
    }

    definition = WorkflowDefinition.model_validate(data)

    assert definition.steps[0].transitions == data["steps"][0]["transitions"]
