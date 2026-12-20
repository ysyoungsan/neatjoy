
from unittest.mock import Mock
from uuid import uuid4

import pytest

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
from schemas import StepExecutionContext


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

    state_data = StateData.model_validate({
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "open",
        },
        "jobs": [
            {
                "id": str(job_id),
                "workflow_id": str(uuid4()),
                "status": "running",
                "steps": [
                    {
                        "key": step.key,
                        "status": "idle",
                    }
                ],
            }
        ],
        "outputs": {},
    })

    return StepExecutionContext(
        state_data=state_data,
        state_version=1,
        job_id=job_id,
        job_attempt_id=uuid4(),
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

    handler.assert_called_once_with(
        provisioner.return_value
    )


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
    })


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

        handler.assert_called_once_with({})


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

    handler.assert_called_once_with({})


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
