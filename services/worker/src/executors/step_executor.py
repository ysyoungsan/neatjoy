
from typing import Any
from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext

from backend_core.schemas.workflow import (
    StepDefinition,
    StepResult,
)


class StepExecutor:
    """Executes an individual Workflow Step."""

    def __init__(
        self,
        handler_registry: HandlerRegistry,
    ):
        self._handler_registry = handler_registry

    def execute(
        self,
        step: StepDefinition,
        context: StepExecutionContext,
    ) -> StepResult:

        handler = self._handler_registry.resolve(
            step.handler
        )

        inputs = self._provision_inputs(
            step,
            context,
        )

        result = handler(inputs)

        if not isinstance(result, StepResult):
            raise TypeError(
                f"Handler must return StepResult: {step.handler}"
            )

        return result

    def _provision_inputs(
        self,
        step: StepDefinition,
        context: StepExecutionContext,
    ) -> dict[str, Any]:

        raise NotImplementedError(
            "Input provisioning is not implemented yet"
        )
