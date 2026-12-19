
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend_core.schemas.workflow import (
    StepDefinition,
    StepResult,
)

from backend_core.schemas.state import StateData

from executors.step_executor import StepExecutor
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
        outcome="valid",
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
