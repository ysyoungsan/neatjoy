
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from backend_core.schemas.reconciliation import ReconciliationResult
from backend_core.schemas.workflow import (
    InputSource,
    StepDefinition,
    StepResult,
    StepOutput
)

from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext

if TYPE_CHECKING:
    from services.lease_renewal import LeaseRenewalService

import json
from uuid import UUID

from pydantic import JsonValue, TypeAdapter


MISSING_INPUT = object()
JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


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

        if not isinstance(context, StepExecutionContext):
            raise TypeError("Normal execution requires StepExecutionContext")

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

        # A StepResult instance can bypass validation through model_copy()
        # or model_construct(). Revalidate at the handler boundary before
        # applying the pinned Step's outcome and output contracts.
        result = StepResult.model_validate(
            result.model_dump(mode="python")
        )

        self._validate_outcome(step, result)
        self._validate_outputs(step, result)

        return result
   
    def execute_reconciliation(
        self, heartbeat: "LeaseRenewalService",
    ) -> ReconciliationResult:
        """Investigate one authorised probe, without performing normal execution.

        The coordinator starts the matching heartbeat after claim commit,
        calls this once for that claim, then owns shutdown and later guarded
        result persistence. No execution transaction or Ticket locks may be
        held by the caller. The heartbeat verifies ownership in independent
        short transactions which have closed before this method invokes the
        handler or returns its findings. Keep the lease active afterwards.

        Do not resolve normal Step inputs from mutable current business data.
        Give the probe verified identifiers only; its trusted read-only
        implementation must locate the original operation and evidence. In
        particular, no lease token, Session, or mutable ORM record is passed.
        Errors propagate, never become confirmed_no_effect or unresolved.
        Findings are not proof, publication or permission to replay a Step.
        """
        ownership = heartbeat.verify_reconciliation_ownership(
            handler_registry=self._handler_registry,
        )
        action, step = ownership.action, ownership.step
        handler = self._handler_registry.resolve_reconciliation(step.handler)
        job = next(item for item in ownership.state_data.jobs if item.id == action.job_id)
        inputs = {
            "ticket_id": str(ownership.state_data.ticket.id),
            "job_id": str(job.id),
            "workflow_id": str(job.workflow_id),
            "job_context_id": str(job.job_context_id) if job.job_context_id is not None else None,
            "step_key": step.key,
            "recovery_action_id": str(action.id),
            "source_job_attempt_id": str(action.source_job_attempt_id),
            "source_step_run_id": str(action.source_step_run_id),
            "reconciliation_job_attempt_id": str(action.target_job_attempt_id),
            "reconciliation_step_run_id": str(action.target_step_run_id),
            "operation_key": ownership.operation_key,
        }
        heartbeat.assert_healthy()
        result = handler(inputs)
        heartbeat.assert_healthy()
        if not isinstance(result, ReconciliationResult):
            raise TypeError("Reconciliation handler must return ReconciliationResult")
        # The contract revalidates instances, including reconstructed outputs.
        # Do not serialise arbitrary objects before validation.
        result = ReconciliationResult.model_validate(result)
        if (result.source_step_run_id != action.source_step_run_id
                or result.reconciliation_step_run_id != action.target_step_run_id):
            raise ValueError("ReconciliationResult StepRun identities do not match ownership")
        if any(item.operation_key != ownership.operation_key for item in result.evidence):
            raise ValueError("Reconciliation evidence operation_key does not match ownership")
        if result.step_result is not None:
            self._validate_outcome(step, result.step_result)
            self._validate_outputs(step, result.step_result)

        # A renewed expiry is expected, but the action, block, pinned Step,
        # State and operation identity must remain the same across the probe.
        current = heartbeat.verify_reconciliation_ownership(
            handler_registry=self._handler_registry,
        )
        if replace(current, lease_expires_at=ownership.lease_expires_at) != ownership:
            raise ValueError("Reconciliation ownership changed during handler execution")
        heartbeat.assert_healthy()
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
