
import pytest
from pydantic import ValidationError

from backend_core.schemas.recovery import RecoveryConfig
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


# Recovery configuration and version compatibility


def recovery_workflow_data(version=3):
    return {
        "schema_version": version,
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


@pytest.mark.parametrize("version", [2, 3])
def test_workflow_without_recovery_defaults_to_manual(version):
    data = recovery_workflow_data(version)
    definition = WorkflowDefinition.model_validate(data)

    for step in definition.steps:
        assert step.recovery is None
        assert step.get_recovery_config() == RecoveryConfig()
        assert step.get_recovery_config().policy == "manual"
        assert step.get_recovery_config().max_retries == 0
        assert "recovery" not in step.model_dump(mode="json", exclude_none=True)

    # Reading a default policy must not materialise it into the pinned Step.
    assert all(step.recovery is None for step in definition.steps)
    assert all("recovery" not in step for step in data["steps"])
    assert definition.schema_version == version

    for exclude_none in (True, False):
        dumped = definition.model_dump(mode="json", exclude_none=exclude_none)
        assert WorkflowDefinition.model_validate(dumped) == definition


@pytest.mark.parametrize("version", [2, 3])
def test_explicit_null_recovery_is_manual(version):
    data = recovery_workflow_data(version)
    data["steps"][0]["recovery"] = None
    definition = WorkflowDefinition.model_validate(data)
    assert definition.steps[0].get_recovery_config().policy == "manual"
    assert definition.steps[0].recovery is None


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"policy": "manual"},
        {"policy": "retry", "max_retries": 3, "retry_delay_seconds": 30},
        {"policy": "reconcile"},
    ],
    ids=["empty", "manual", "retry", "reconcile"],
)
def test_legacy_workflow_rejects_recovery_configuration(config):
    data = recovery_workflow_data(2)
    data["steps"][0]["recovery"] = config
    with pytest.raises(ValidationError, match="requires Workflow schema version 3"):
        WorkflowDefinition.model_validate(data)


def test_workflow_pins_recovery_per_step_and_preserves_routing():
    data = recovery_workflow_data()
    data["steps"][0]["recovery"] = {
        "policy": "retry", "max_retries": 3, "retry_delay_seconds": 30,
    }
    data["steps"][1]["recovery"] = {"policy": "reconcile"}
    data["steps"][2]["recovery"] = {"policy": "manual"}
    definition = WorkflowDefinition.model_validate(data)
    assert definition.schema_version == 3
    assert definition.steps[0].get_recovery_config() == RecoveryConfig(
        policy="retry", max_retries=3, retry_delay_seconds=30,
    )
    assert definition.steps[1].get_recovery_config().policy == "reconcile"
    assert definition.steps[1].get_recovery_config().max_retries == 0
    assert definition.steps[2].get_recovery_config().policy == "manual"

    for step, raw_step in zip(definition.steps, data["steps"]):
        assert step.transitions == raw_step.get("transitions")
    assert definition.steps[0].get_destinations() == ["generate_quote", "owner_review"]
    assert definition.steps[1].get_destinations() == ["generate_quote", "$declined"]
    assert definition.steps[2].get_destinations() == ["$next"]
    assert WorkflowDefinition.model_validate_json(definition.model_dump_json()) == definition


@pytest.mark.parametrize(
    "config",
    [
        {"policy": "unknown"},
        {"policy": "retry"},
        {"policy": "retry", "max_retries": -1},
        {"policy": "manual", "max_retries": 1},
        {"policy": "reconcile", "retry_delay_seconds": 30},
    ],
)
def test_workflow_rejects_invalid_recovery_configuration(config):
    data = recovery_workflow_data()
    data["steps"][0]["recovery"] = config
    with pytest.raises(ValidationError, match="recovery"):
        WorkflowDefinition.model_validate(data)


@pytest.mark.parametrize("version", [1, 4, "3", None])
def test_unsupported_workflow_schema_version(version):
    with pytest.raises(ValidationError, match="schema_version"):
        WorkflowDefinition.model_validate(recovery_workflow_data(version))


@pytest.mark.parametrize(
    "destination, message",
    [("missing_step", "unknown destination"), ("assess_condition", "must point forward")],
)
def test_workflow_with_recovery_rejects_invalid_transitions(destination, message):
    data = recovery_workflow_data()
    data["steps"][0]["recovery"] = {"policy": "retry", "max_retries": 1}
    data["steps"][0]["transitions"]["regular"] = destination
    with pytest.raises(ValidationError, match=message):
        WorkflowDefinition.model_validate(data)


def test_workflow_with_recovery_rejects_unreachable_steps():
    data = recovery_workflow_data()
    data["steps"][0].pop("transitions")
    data["steps"][0]["next"] = "$completed"
    data["steps"][0]["recovery"] = {"policy": "retry", "max_retries": 1}
    with pytest.raises(ValidationError, match="unreachable steps"):
        WorkflowDefinition.model_validate(data)


def test_effective_recovery_revalidates_unchecked_model_copy():
    definition = WorkflowDefinition.model_validate(recovery_workflow_data())
    step = definition.steps[0].model_copy(update={
        "recovery": RecoveryConfig().model_copy(update={"max_retries": 3}),
    })
    with pytest.raises(ValidationError, match="Manual policy"):
        step.get_recovery_config()
