
from dataclasses import dataclass
from typing import Literal
from pydantic import BaseModel
from collections.abc import Callable
from crewai.flow.flow import Flow, start, listen, router

from backend_core.schemas.workflow import StepResult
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


class JobFlowState(BaseModel):
    """Temporary runtime state for CrewAI JobFlow."""

    workflow: WorkflowDefinition | None = None
    job: JobProgress | None = None
    routing_decision: RoutingDecision | None = None
    step_result: StepResult | None = None


class JobFlow(Flow[JobFlowState]):
    """Generic definition-driven CrewAI JobFlow."""

    def __init__(
        self,
        step_executor: Callable[[StepDefinition], StepResult] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)

        self._step_executor = step_executor


    @start()
    def initialize(self) -> str:
        if self.state.workflow is None:
            raise ValueError("Workflow is required")

        if self.state.job is None:
            raise ValueError("Job progress is required")

        return "initialized"
    

    @listen(initialize)
    def select_step(self) -> RoutingDecision:
        workflow = self.state.workflow
        job = self.state.job

        if workflow is None or job is None:
            raise ValueError("JobFlow is not initialized")

        decision = self.determine_eligible_step(
            workflow,
            job,
        )

        self.state.routing_decision = decision

        return decision


    @router(select_step)
    def route_step(self) -> Literal[
        "step_ready",
        "finish_job",
    ]:
        decision = self.state.routing_decision

        if decision is None:
            raise ValueError("Routing decision is required")

        if decision.status == "ready":
            return "step_ready"

        return "finish_job"


    @listen("step_ready")
    def execute_step(self) -> StepResult:
        decision = self.state.routing_decision

        if (
            decision is None
            or decision.status != "ready"
            or decision.step is None
        ):
            raise ValueError("No eligible step to execute")

        if self._step_executor is None:
            raise ValueError("StepExecutor is required")

        result = self._step_executor(decision.step)

        self.state.step_result = result

        return result
    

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
