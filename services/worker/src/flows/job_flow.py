
from dataclasses import dataclass
from typing import Literal

from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import (
    StepDefinition,
    WorkflowDefinition,
)


RoutingStatus = Literal[
    "ready",
    "waiting",
    "recovery_required",
    "completed",
    "declined",
    "failed",
]


@dataclass(frozen=True)
class RoutingDecision:
    status: RoutingStatus
    step: StepDefinition | None = None


class JobFlow:
    """Generic JobFlow routing logic."""

    def resolve_transition(
        self,
        workflow: WorkflowDefinition,
        step_key: str,
        outcome: str | None = None,
    ) -> str:

        for index, step in enumerate(workflow.steps):
            if step.key == step_key:
                break
        else:
            raise ValueError(f"Unknown step: {step_key}")

        if step.transitions is not None:

            if outcome is None or outcome not in step.transitions:
                raise ValueError(
                    f"{step_key}: missing or unknown outcome {outcome!r}"
                )

            target = step.transitions[outcome]

        else:

            if outcome is not None:
                raise ValueError(
                    f"{step_key}: unexpected outcome {outcome!r}"
                )

            target = step.next or "$next"

        if target == "$next":

            next_index = index + 1

            if next_index < len(workflow.steps):
                return workflow.steps[next_index].key

            return "$completed"

        return target

    def determine_eligible_step(
        self,
        workflow: WorkflowDefinition,
        job: JobProgress,
    ) -> RoutingDecision:

        workflow_keys = [
            step.key for step in workflow.steps
        ]

        state_keys = [
            step.key for step in job.steps
        ]

        if workflow_keys != state_keys:
            raise ValueError(
                "Workflow and State steps do not match"
            )

        if job.status in ("completed", "declined", "failed"):
            return RoutingDecision(job.status)

        definitions = {
            step.key: step for step in workflow.steps
        }

        progress = {
            step.key: step for step in job.steps
        }

        step_key = workflow_keys[0]

        while step_key not in ("$completed", "$declined"):

            definition = definitions[step_key]
            saved = progress[step_key]

            if saved.status == "completed":

                step_key = self.resolve_transition(
                    workflow,
                    step_key,
                    saved.outcome,
                )

                continue

            if saved.status == "idle":
                return RoutingDecision("ready", definition)

            if saved.status == "waiting":
                return RoutingDecision("waiting", definition)

            if saved.status == "running":
                return RoutingDecision(
                    "recovery_required",
                    definition,
                )

            if saved.status == "failed":
                return RoutingDecision("failed", definition)

            raise ValueError(
                f"Selected execution path contains skipped step: {step_key}"
            )

        if step_key == "$completed":
            return RoutingDecision("completed")

        return RoutingDecision("declined")
