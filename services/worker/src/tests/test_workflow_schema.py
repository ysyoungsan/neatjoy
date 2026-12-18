
import pytest
from pydantic import ValidationError

from backend_core.schemas.workflow import WorkflowDefinition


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
                    "rejected": "$declined",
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
