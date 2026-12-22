
from uuid import uuid4
from dataclasses import dataclass
from typing import Literal
from pydantic import BaseModel
from collections.abc import Callable
from crewai.flow.flow import Flow, start, listen, router, or_

from backend_core.schemas.workflow import StepResult
from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import (
    StepDefinition,
    WorkflowDefinition,
)

from schemas import JobResult, JobResultStatus


RoutingStatus = Literal["ready", JobResultStatus]


@dataclass(frozen=True)
class RoutingDecision:
    status: RoutingStatus
    step: StepDefinition | None = None
    job_outcome: str | None = None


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
    

    @listen(or_(initialize, "continue_job"))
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


    
    @listen(execute_step)
    def commit_result(self) -> JobProgress:
        workflow = self.state.workflow
        job = self.state.job
        decision = self.state.routing_decision
        result = self.state.step_result

        if workflow is None or job is None:
            raise ValueError("JobFlow is not initialized")

        if (
            decision is None
            or decision.status != "ready"
            or decision.step is None
        ):
            raise ValueError("No eligible step")

        if result is None:
            raise ValueError("StepResult is required")

        if decision.step.outputs or result.outputs:
            raise NotImplementedError(
                "Output persistence is not implemented yet"
            )

        step_keys = [
            step.key for step in workflow.steps
        ]

        index = step_keys.index(decision.step.key)

        # Prepare a new copy of Job progress.
        data = job.model_dump(mode="json")

        step = data["steps"][index]

        if step["status"] != "idle":
            raise ValueError("Step is not idle")

        # Validate transition before updating progress.
        target = None

        if result.status == "completed":
            target = self.resolve_transition(
                workflow,
                decision.step.key,
                result.outcome,
            )

        # Update Step progress.
        step.update(
            status=result.status,
            step_run_id=str(uuid4()),
            outcome=result.outcome,
        )

        # Update Job progress. A business decline is normal completion.
        data["outcome"] = None

        if result.status == "waiting":
            data["status"] = "waiting"

        elif result.status == "failed":
            data["status"] = "failed"

        elif target == "$declined":
            data["status"] = "completed"
            data["outcome"] = "declined"
            # Preserve the specific business reason on the completed Step.
            # As before, later Steps are left idle or skipped, never executed.
            for remaining in data["steps"][index + 1:]:
                if remaining["status"] not in ("idle", "skipped"):
                    raise ValueError(
                        f"Cannot decline after executed step: {remaining['key']}"
                    )

        else:
            if target == "$completed":
                data["status"] = "completed"
                next_index = len(step_keys)

            else:
                data["status"] = "running"
                next_index = step_keys.index(target)

            # Mark unselected Steps as skipped.
            for skipped in data["steps"][index + 1:next_index]:

                if skipped["status"] not in ("idle", "skipped"):
                    raise ValueError(
                        f"Cannot skip executed step: {skipped['key']}"
                    )

                skipped.update(
                    status="skipped",
                    step_run_id=None,
                    outcome=None,
                )

        # Validate and replace runtime Job progress.
        updated_job = JobProgress.model_validate(data)

        self.state.job = updated_job

        return updated_job   


    @router(commit_result)
    def route_result(self) -> Literal[
        "continue_job",
        "finish_job",
    ]:
        job = self.state.job

        if job is None:
            raise ValueError("Job progress is required")

        if job.status == "running":
            return "continue_job"

        if job.status in (
            "waiting",
            "completed",
            "failed",
        ):
            return "finish_job"

        raise ValueError(
            f"Unexpected job status: {job.status}"
        )    


    
    @listen("finish_job")
    def finish(self) -> JobResult:
        workflow = self.state.workflow
        job = self.state.job

        if workflow is None or job is None:
            raise ValueError("JobFlow is not initialized")

        # Determine the final result using the latest Job progress.
        decision = self.determine_eligible_step(
            workflow,
            job,
        )

        if decision.status == "ready":
            raise ValueError(
                "Cannot finish while a step is ready"
            )

        # Routing is read-only. If replay of saved Steps reaches a terminal
        # result (or a waiting Step), normalize only the temporary Job snapshot.
        # The new JobResult contract requires normal results to match Job.status.
        # Recovery-required remains a runtime disposition, not a Job status.
        if decision.status != "recovery_required":
            if (
                job.status != decision.status
                or job.outcome != decision.job_outcome
            ):
                data = job.model_dump(mode="json")
                data["status"] = decision.status
                data["outcome"] = decision.job_outcome
                job = JobProgress.model_validate(data)
                self.state.job = job

        return JobResult(
            status=decision.status,
            job=job.model_copy(deep=True),
        )
    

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

        if job.status == "completed":
            return RoutingDecision("completed", job_outcome=job.outcome)

        if job.status == "failed":
            return RoutingDecision("failed")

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

        if step_key == "$declined":
            # Replay uses the exact pinned transition keys. The Job outcome
            # is normalized even if an older Workflow used another Step outcome.
            return RoutingDecision("completed", job_outcome="declined")

        return RoutingDecision("completed")
