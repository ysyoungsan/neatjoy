import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from backend_core.schemas.workflow import (
    InputSource,
    StepDefinition,
    StepResult,
    StepOutput
)

from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext


MISSING_INPUT = object()
JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


InputResolver = Callable[
    [str, StepExecutionContext],
    Any,
]


@dataclass(frozen=True)
class KeyedInputResolver:
    """Expose finite input keys to discovery without reading any records."""

    keys: tuple[str, ...]
    resolve: InputResolver

    def __call__(self, key: str, context: StepExecutionContext) -> Any:
        if key not in self.keys:
            raise ValueError(f"Unsupported input key: {key}")
        return self.resolve(key, context)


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


    def supports_step(self, step: StepDefinition) -> bool:
        """Check local capabilities without resolving inputs or calling handlers."""
        if not self._handler_registry.is_registered(step.handler):
            return False
        for requirement in step.inputs:
            resolver = self._input_resolvers.get(requirement.source)
            if resolver is None or (isinstance(resolver, KeyedInputResolver) and requirement.key not in resolver.keys):
                return False
        return True

    def execute(
        self,
        step: StepDefinition,
        context: StepExecutionContext,
    ) -> StepResult:

        if not isinstance(context, StepExecutionContext):
            raise TypeError("Normal execution requires StepExecutionContext")
        identity = context.identity
        if identity.step_key != step.key or not any(
            saved.key == step.key and saved.status == "running" and saved.step_run_id == identity.step_run_id
            for saved in context.job.steps
        ):
            raise ValueError("Step identity does not match the running Step")

        handler = self._handler_registry.resolve(
            step.handler
        )

        inputs = self._provision_inputs(
            step,
            context,
        )

        result = handler(inputs, identity)

        if not isinstance(result, StepResult):
            raise TypeError(
                f"Handler must return StepResult: {step.handler}"
            )

        # A StepResult instance can bypass validation through model_copy()
        # or model_construct(). Revalidate at the handler boundary before
        # applying the pinned Step's outcome and output contracts.
        result = StepResult.model_validate(
            result.model_dump(mode="python")
        )

        self.validate_result(step, result)

        return result

    def validate_result(self, step: StepDefinition, result: StepResult) -> None:
        """Apply the pinned contract to a normal or reconstructed business result."""
        self._validate_outcome(step, result)
        self._validate_outputs(step, result)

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


    def _validate_outcome(
        self,
        step: StepDefinition,
        result: StepResult,
    ) -> None:

        if result.status != "completed":

            if result.outcome is not None:
                raise ValueError(
                    "Outcome is only allowed for completed steps"
                )

            return

        if step.transitions is not None:

            if (
                result.outcome is None
                or result.outcome not in step.transitions
            ):
                raise ValueError(
                    f"{step.key}: missing or unknown "
                    f"outcome {result.outcome!r}"
                )

        elif result.outcome is not None:
            raise ValueError(
                f"{step.key}: unexpected outcome "
                f"{result.outcome!r}"
            )



    def _validate_outputs(
        self,
        step: StepDefinition,
        result: StepResult,
    ) -> None:

        if result.status == "failed":
            if result.outputs:
                raise ValueError(
                    "Failed steps cannot produce outputs"
                )

            return

        definitions = {
            output.key: output
            for output in step.outputs
        }

        # Validate supplied outputs.
        for key, value in result.outputs.items():

            if key not in definitions:
                raise ValueError(
                    f"{step.key}: undeclared output {key!r}"
                )

            self._validate_output_value(
                definitions[key],
                value,
            )

        # Completed Steps must supply all required outputs.
        if result.status == "completed":

            for output in step.outputs:

                if (
                    output.required
                    and output.key not in result.outputs
                ):
                    raise ValueError(
                        f"Required output is missing: {output.key}"
                    )



    def _validate_output_value(
        self,
        definition: StepOutput,
        value: Any,
    ) -> None:

        try:
            JSON_VALUE_ADAPTER.validate_python(
                value,
                strict=True,
            )

            json.dumps(
                value,
                allow_nan=False,
            )

        except (TypeError, ValueError) as error:
            raise ValueError(
                f"{definition.key}: output must be JSON-compatible"
            ) from error

        if definition.type == "value":
            return

        if definition.type == "reference":

            if not isinstance(value, dict):
                raise ValueError(
                    f"{definition.key}: invalid reference output"
                )

            if value.get("entity") != definition.entity:
                raise ValueError(
                    f"{definition.key}: invalid reference output entity"
                )

            record_id = value.get("id")

            if not isinstance(record_id, str):
                raise ValueError(
                    f"{definition.key}: invalid reference output ID"
                )

            try:
                UUID(record_id)

            except ValueError as error:
                raise ValueError(
                    f"{definition.key}: invalid reference output ID"
                ) from error

            return

        if definition.type == "file":

            if not isinstance(value, dict):
                raise ValueError(
                    f"{definition.key}: invalid file output"
                )

            for key in ("bucket", "path"):

                field_value = value.get(key)

                if (
                    not isinstance(field_value, str)
                    or not field_value.strip()
                ):
                    raise ValueError(
                        f"{definition.key}: invalid file output {key}"
                    )

            return

        raise ValueError(
            f"Unsupported output type: {definition.type}"
        )
