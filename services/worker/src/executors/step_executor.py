
from collections.abc import Callable, Mapping
from typing import Any

from backend_core.schemas.workflow import (
    InputSource,
    StepDefinition,
    StepResult,
)

from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext


MISSING_INPUT = object()


InputResolver = Callable[
    [str, StepExecutionContext],
    Any,
]


class StepExecutor:
    """Executes an individual Workflow Step."""

    def __init__(
        self,
        handler_registry: HandlerRegistry,
        input_resolvers: Mapping[
            InputSource, InputResolver
        ] | None = None,
    ):
        self._handler_registry = handler_registry
        self._input_resolvers = dict(
            input_resolvers or {}
        )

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

        inputs: dict[str, Any] = {}

        for requirement in step.inputs:

            resolver = self._input_resolvers.get(
                requirement.source
            )

            if resolver is None:
                raise ValueError(
                    "No input resolver registered for source: "
                    f"{requirement.source}"
                )

            value = resolver(
                requirement.key,
                context,
            )

            if value is MISSING_INPUT:

                if requirement.required:
                    raise ValueError(
                        "Required input is missing: "
                        f"{requirement.key}"
                    )

                continue

            inputs[requirement.key] = value

        return inputs
