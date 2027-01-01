from dataclasses import FrozenInstanceError, replace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.workflow import (
    StepDefinition,
    StepResult,
)

from backend_core.schemas.state import StateData

from executors.step_executor import (
    MISSING_INPUT,
    StepExecutor,
)
from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext, StepIdentity


# Fixtures

@pytest.fixture
def step():
    return StepDefinition(
        key="validate_request",
        type="function",
        handler="validate_request",
        inputs=[
            {
                "key": "booking_request",
                "source": "ticket",
            }
        ],
    )


@pytest.fixture
def context(step):
    job_id = uuid4()
    run_id = uuid4()

    state_data = StateData.model_validate({
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "in_progress",
        },
        "jobs": [
            {
                "id": str(job_id),
                "workflow_id": str(uuid4()),
                "status": "running",
                "steps": [
                    {
                        "key": step.key,
                        "status": "running",
                        "step_run_id": str(run_id),
                    }
                ],
            }
        ],
        "outputs": {},
    })

    return StepExecutionContext(
        state_data=state_data,
        state_version=1,
        identity=StepIdentity(
            state_data.ticket.id, job_id, uuid4(), run_id, step.key, f"{job_id}:{step.key}",
        ),
        lease_token=uuid4(),
    )


@pytest.fixture
def registry():
    return HandlerRegistry()


@pytest.fixture
def executor(registry):
    return StepExecutor(
        handler_registry=registry,
    )


@pytest.fixture
def provisioner(executor, monkeypatch):
    mock = Mock(
        return_value={
            "booking_request": {
                "bathrooms": 2,
            }
        }
    )

    monkeypatch.setattr(
        executor,
        "_provision_inputs",
        mock,
    )

    return mock


@pytest.fixture
def conditional_step(step):
    data = step.model_dump(mode="json")

    data["transitions"] = {
        "valid": "assess_condition",
        "missing_information": "request_information",
        "unsupported_service": "$declined",
    }

    return StepDefinition.model_validate(data)



# Output validation fixtures

@pytest.fixture
def output_step(step):
    data = step.model_dump(mode="json")

    data["outputs"] = [
        {
            "key": "assessment",
            "type": "value",
            "required": True,
        },
        {
            "key": "approval",
            "type": "reference",
            "entity": "Approval",
            "required": True,
        },
        {
            "key": "quote_file",
            "type": "file",
            "required": True,
        },
    ]

    return StepDefinition.model_validate(data)


@pytest.fixture
def valid_outputs():
    return {
        "assessment": {
            "condition": "regular",
        },
        "approval": {
            "entity": "Approval",
            "id": str(uuid4()),
        },
        "quote_file": {
            "bucket": "quotes",
            "path": "quote.pdf",
        },
    }


@pytest.fixture
def execute_output_result(
    registry,
    executor,
    context,
    provisioner,
):
    def run(step, outputs, status="completed"):
        result = StepResult(
            status=status,
            outputs=outputs,
        )

        registry.register(
            step.handler,
            Mock(return_value=result),
        )

        return executor.execute(
            step,
            context,
        )

    return run



# Test 1: Successful handler execution

def test_execute_handler(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    expected = StepResult(
        status="completed",
    )

    handler = Mock(return_value=expected)

    registry.register(
        "validate_request",
        handler,
    )

    result = executor.execute(step, context)

    assert result == expected

    provisioner.assert_called_once_with(
        step,
        context,
    )

    handler.assert_called_once_with(provisioner.return_value, context.identity)
    identity = handler.call_args.args[1]
    assert not hasattr(identity, "lease_token") and not hasattr(identity, "state_data")
    with pytest.raises(FrozenInstanceError):
        identity.step_key = "other"


@pytest.mark.parametrize("change", [{"step_key": "other"}, {"step_run_id": uuid4()}])
def test_rejects_mismatched_identity_before_resolving_inputs(step, context, registry, executor, provisioner, change):
    handler = Mock()
    registry.register(step.handler, handler)
    context.identity = replace(context.identity, **change)
    with pytest.raises(ValueError, match="running Step"):
        executor.execute(step, context)
    provisioner.assert_not_called()
    handler.assert_not_called()


# Test 2: Unknown handler

def test_unknown_handler(
    step,
    context,
    executor,
    provisioner,
):
    with pytest.raises(
        KeyError,
        match="Unknown handler",
    ):
        executor.execute(step, context)

    provisioner.assert_not_called()


# Test 3: Invalid handler result

def test_invalid_handler_result(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    registry.register(
        "validate_request",
        Mock(return_value=None),
    )

    with pytest.raises(
        TypeError,
        match="Handler must return StepResult",
    ):
        executor.execute(step, context)


# Test 4: Handler execution error

def test_handler_execution_error(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    registry.register(
        "validate_request",
        Mock(
            side_effect=RuntimeError(
                "Handler execution failed"
            )
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="Handler execution failed",
    ):
        executor.execute(step, context)


# Test 5: Input provisioning error

def test_input_provisioning_error(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    handler = Mock()

    registry.register(
        "validate_request",
        handler,
    )

    provisioner.side_effect = ValueError(
        "Required input is missing"
    )

    with pytest.raises(
        ValueError,
        match="Required input is missing",
    ):
        executor.execute(step, context)

    handler.assert_not_called()



# Test 6: Provision inputs from multiple sources

def test_provision_multiple_inputs(
    step,
    context,
    registry,
):
    data = step.model_dump(mode="json")

    data["inputs"].extend([
        {
            "key": "pricing_rules",
            "source": "context",
        },
        {
            "key": "condition_assessment",
            "source": "output",
        },
    ])

    step = StepDefinition.model_validate(data)

    ticket_resolver = Mock(
        return_value={"bathrooms": 2}
    )

    context_resolver = Mock(
        return_value={"price_per_bathroom": 75}
    )

    output_resolver = Mock(
        return_value={"condition": "regular"}
    )

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": ticket_resolver,
            "context": context_resolver,
            "output": output_resolver,
        },
    )

    executor.execute(step, context)

    ticket_resolver.assert_called_once_with(
        "booking_request",
        context,
    )

    context_resolver.assert_called_once_with(
        "pricing_rules",
        context,
    )

    output_resolver.assert_called_once_with(
        "condition_assessment",
        context,
    )

    handler.assert_called_once_with({
        "booking_request": {"bathrooms": 2},
        "pricing_rules": {"price_per_bathroom": 75},
        "condition_assessment": {"condition": "regular"},
    }, context.identity)


# Test 7: Required and optional missing inputs

@pytest.mark.parametrize("required", [True, False])
def test_missing_input(
    step,
    context,
    registry,
    required,
):
    data = step.model_dump(mode="json")
    data["inputs"][0]["required"] = required

    step = StepDefinition.model_validate(data)

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": Mock(return_value=MISSING_INPUT),
        },
    )

    if required:
        with pytest.raises(
            ValueError,
            match="Required input is missing",
        ):
            executor.execute(step, context)

        handler.assert_not_called()

    else:
        executor.execute(step, context)

        handler.assert_called_once_with({}, context.identity)


# Test 8: Unregistered input resolver

@pytest.mark.parametrize("required", [True, False])
def test_unregistered_input_resolver(
    step,
    context,
    registry,
    required,
):
    data = step.model_dump(mode="json")
    data["inputs"][0]["required"] = required

    step = StepDefinition.model_validate(data)

    handler = Mock()

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
    )

    with pytest.raises(
        ValueError,
        match="No input resolver registered",
    ):
        executor.execute(step, context)

    handler.assert_not_called()


# Test 9: Resolver execution error

def test_resolver_execution_error(
    step,
    context,
    registry,
):
    handler = Mock()

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": Mock(
                side_effect=RuntimeError(
                    "Database connection failed"
                )
            ),
        },
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        executor.execute(step, context)

    handler.assert_not_called()


# Test 10: No declared inputs

def test_no_declared_inputs(
    step,
    context,
    registry,
):
    data = step.model_dump(mode="json")
    data["inputs"] = []

    step = StepDefinition.model_validate(data)

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
    )

    executor.execute(step, context)

    handler.assert_called_once_with({}, context.identity)


# Test 11: Valid conditional outcomes

@pytest.mark.parametrize(
    "outcome",
    [
        "valid",
        "missing_information",
        "unsupported_service",
    ],
)
def test_valid_conditional_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    outcome,
):
    expected = StepResult(
        status="completed",
        outcome=outcome,
    )

    registry.register(
        conditional_step.handler,
        Mock(return_value=expected),
    )

    result = executor.execute(
        conditional_step,
        context,
    )

    assert result == expected


# Test 12: Invalid conditional outcomes

@pytest.mark.parametrize(
    "outcome",
    [None, "unknown_outcome"],
)
def test_invalid_conditional_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    outcome,
):
    registry.register(
        conditional_step.handler,
        Mock(
            return_value=StepResult(
                status="completed",
                outcome=outcome,
            )
        ),
    )

    with pytest.raises(
        ValueError,
        match="missing or unknown outcome",
    ):
        executor.execute(
            conditional_step,
            context,
        )


# Test 13: Unconditional transitions

@pytest.mark.parametrize(
    "next_target",
    [None, "$next"],
)
@pytest.mark.parametrize(
    "outcome",
    [None, "valid"],
)
def test_unconditional_outcome(
    step,
    context,
    registry,
    executor,
    provisioner,
    next_target,
    outcome,
):
    data = step.model_dump(mode="json")
    data["next"] = next_target

    step = StepDefinition.model_validate(data)

    expected = StepResult(
        status="completed",
        outcome=outcome,
    )

    registry.register(
        step.handler,
        Mock(return_value=expected),
    )

    if outcome is None:
        result = executor.execute(step, context)
        assert result == expected

    else:
        with pytest.raises(
            ValueError,
            match="unexpected outcome",
        ):
            executor.execute(step, context)


# Test 14: Waiting and failed Steps

@pytest.mark.parametrize(
    "status",
    ["waiting", "failed"],
)
@pytest.mark.parametrize(
    "conditional",
    [True, False],
)
def test_unfinished_step_outcome(
    step,
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    status,
    conditional,
):
    selected_step = (
        conditional_step if conditional else step
    )

    expected = StepResult(status=status)

    registry.register(
        selected_step.handler,
        Mock(return_value=expected),
    )

    result = executor.execute(
        selected_step,
        context,
    )

    assert result.status == status
    assert result.outcome is None


# Test 15: Outcome on an unfinished Step

@pytest.mark.parametrize(
    "status",
    ["waiting", "failed"],
)
def test_unexpected_unfinished_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    status,
):
    # model_copy(update=...) bypasses Pydantic validation.
    invalid_result = StepResult(
        status=status,
    ).model_copy(
        update={"outcome": "valid"}
    )

    registry.register(
        conditional_step.handler,
        Mock(return_value=invalid_result),
    )

    with pytest.raises(
        ValueError,
        match="Outcome is only allowed",
    ):
        executor.execute(
            conditional_step,
            context,
        )


# Test 16: Valid outputs

@pytest.mark.parametrize(
    "value",
    [
        {"condition": "regular"},
        None,
        False,
        0,
    ],
)
def test_valid_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["assessment"] = value

    result = execute_output_result(
        output_step,
        valid_outputs,
    )

    assert result.status == "completed"
    assert result.outputs == valid_outputs


# Test 17: Missing required output

@pytest.mark.parametrize(
    "missing_key",
    ["assessment", "approval", "quote_file"],
)
def test_missing_required_output(
    output_step,
    valid_outputs,
    execute_output_result,
    missing_key,
):
    del valid_outputs[missing_key]

    with pytest.raises(
        ValueError,
        match="Required output is missing",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 18: Missing optional output

def test_missing_optional_output(
    output_step,
    valid_outputs,
    execute_output_result,
):
    data = output_step.model_dump(mode="json")

    data["outputs"][2]["required"] = False

    step = StepDefinition.model_validate(data)

    del valid_outputs["quote_file"]

    result = execute_output_result(
        step,
        valid_outputs,
    )

    assert result.status == "completed"
    assert "quote_file" not in result.outputs


# Test 19: Waiting Step outputs

@pytest.mark.parametrize(
    "include_approval",
    [True, False],
)
def test_waiting_step_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    include_approval,
):
    outputs = {}

    if include_approval:
        outputs["approval"] = valid_outputs["approval"]

    result = execute_output_result(
        output_step,
        outputs,
        status="waiting",
    )

    assert result.status == "waiting"
    assert result.outputs == outputs


# Test 20: Undeclared output

@pytest.mark.parametrize(
    "status",
    ["completed", "waiting"],
)
def test_undeclared_output(
    output_step,
    valid_outputs,
    execute_output_result,
    status,
):
    valid_outputs["unknown_output"] = "unexpected"

    with pytest.raises(
        ValueError,
        match="undeclared output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
            status=status,
        )


# Test 21: Invalid reference output

@pytest.mark.parametrize(
    "status",
    ["completed", "waiting"],
)
@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        {
            "entity": "Quote",
            "id": str(uuid4()),
        },
        {
            "entity": "Approval",
        },
        {
            "entity": "Approval",
            "id": "invalid_uuid",
        },
    ],
)
def test_invalid_step_reference_output(
    output_step,
    valid_outputs,
    execute_output_result,
    status,
    value,
):
    valid_outputs["approval"] = value

    with pytest.raises(
        ValueError,
        match="invalid reference output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
            status=status,
        )


# Test 22: Invalid file output

@pytest.mark.parametrize(
    "value",
    [
        {},
        {"bucket": "quotes"},
        {
            "bucket": " ",
            "path": "quote.pdf",
        },
    ],
)
def test_invalid_step_file_output(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["quote_file"] = value

    with pytest.raises(
        ValueError,
        match="invalid file output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 23: Invalid JSON output

@pytest.mark.parametrize(
    "value",
    [
        object(),
        (1, 2),
        {1: "invalid key"},
        float("nan"),
        {"nested": [float("inf")]},
    ],
)
def test_invalid_json_output(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["assessment"] = value

    with pytest.raises(
        ValueError,
        match="output must be JSON-compatible",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 24: Failed Step outputs

@pytest.mark.parametrize(
    "has_outputs",
    [True, False],
)
def test_failed_step_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    has_outputs,
):
    outputs = valid_outputs if has_outputs else {}

    if has_outputs:
        with pytest.raises(
            ValueError,
            match="Failed steps cannot produce outputs",
        ):
            execute_output_result(
                output_step,
                outputs,
                status="failed",
            )

    else:
        result = execute_output_result(
            output_step,
            outputs,
            status="failed",
        )

        assert result.status == "failed"
        assert result.outputs == {}


# Test 25: Approval decisions are business outcomes, not execution statuses.

@pytest.fixture
def approval_step():
    return StepDefinition.model_validate({
        "key": "customer_approval",
        "type": "approval",
        "handler": "request_quote_approval",
        "transitions": {
            "approved": "$next",
            "declined": "$declined",
        },
        "outputs": [
            {
                "key": "approval",
                "type": "reference",
                "entity": "Approval",
            },
        ],
    })


@pytest.fixture
def approval_context(context, approval_step):
    context.job.steps[0].key = approval_step.key
    context.identity = replace(
        context.identity, step_key=approval_step.key, operation_key=f"{context.job_id}:{approval_step.key}",
    )
    return context


@pytest.mark.parametrize("outcome", ["approved", "declined"])
def test_approval_business_outcome(approval_step, registry, executor, approval_context, outcome):
    approval = {"entity": "Approval", "id": str(uuid4())}
    handler = Mock(return_value=StepResult(
        status="completed", outcome=outcome, outputs={"approval": approval},
    ))
    registry.register(approval_step.handler, handler)

    result = executor.execute(approval_step, approval_context)

    assert result.status == "completed"
    assert result.outcome == outcome
    assert result.outputs == {"approval": approval}
    handler.assert_called_once_with({}, approval_context.identity)


def test_declined_approval_requires_declared_outputs(approval_step, registry, executor, approval_context):
    registry.register(approval_step.handler, Mock(return_value=StepResult(
        status="completed", outcome="declined",
    )))

    with pytest.raises(ValueError, match="Required output is missing: approval"):
        executor.execute(approval_step, approval_context)


# Test 26: Preserve the exact outcome keys of historical pinned definitions.
# The legacy spelling is allowed only when the pinned definition declares it.

@pytest.mark.parametrize(
    "pinned_outcome, handler_outcome, accepted",
    [
        ("rejected", "rejected", True),
        ("rejected", "declined", False),
        ("declined", "rejected", False),
    ],
    ids=["legacy_exact_match", "legacy_not_implicitly_remapped", "new_not_implicitly_remapped"],
)
def test_pinned_approval_outcome_compatibility(
    approval_step, registry, executor, approval_context, pinned_outcome, handler_outcome, accepted,
):
    data = approval_step.model_dump(mode="json")
    data["transitions"] = {"approved": "$next", pinned_outcome: "$declined"}
    pinned_step = StepDefinition.model_validate(data)
    expected = StepResult(
        status="completed",
        outcome=handler_outcome,
        outputs={"approval": {"entity": "Approval", "id": str(uuid4())}},
    )
    handler = Mock(return_value=expected)
    registry.register(pinned_step.handler, handler)

    if accepted:
        assert executor.execute(pinned_step, approval_context) == expected
    else:
        with pytest.raises(ValueError, match="missing or unknown outcome"):
            executor.execute(pinned_step, approval_context)
    handler.assert_called_once_with({}, approval_context.identity)


# Test 27: Invalid lifecycle values cannot bypass StepResult validation.

@pytest.mark.parametrize(
    "invalid_status",
    ["declined", "running", "yielded", "interrupted", "recovery_required"],
)
def test_invalid_handler_result_status(
    step, registry, executor, context, provisioner, invalid_status,
):
    invalid_result = StepResult(status="completed").model_copy(
        update={"status": invalid_status}
    )
    registry.register(step.handler, Mock(return_value=invalid_result))

    with pytest.raises(ValidationError, match="status"):
        executor.execute(step, context)
