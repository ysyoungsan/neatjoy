"""Normal Job execution from a committed JobAttempt and versioned State."""

from dataclasses import dataclass
from typing import Literal

from crewai.flow.flow import Flow, listen, or_, router, start
from pydantic import BaseModel, Field

from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from schemas import JobResult, JobResultStatus
from services.step_execution import StepExecutionService


RoutingStatus = Literal["ready", JobResultStatus]


@dataclass(frozen=True)
class RoutingDecision:
    status: RoutingStatus
    step: StepDefinition | None = None
    job_outcome: str | None = None


class JobFlowState(BaseModel):
    """Temporary routing data. Credentials and database sessions stay outside CrewAI."""

    workflow: WorkflowDefinition | None = None
    job: JobProgress | None = None
    state_version: int | None = Field(default=None, ge=1)
    routing_decision: RoutingDecision | None = None


class JobFlow(Flow[JobFlowState]):
    """One routing loop for a new, resumed or repaired Job."""

    def __init__(self, execution: StepExecutionService | None = None, **kwargs):
        super().__init__(**kwargs)
        # Routing helpers are also used for read-only recovery assessment.
        self._execution = execution

    @start()
    def initialize(self) -> None:
        if self._execution is None:
            raise ValueError("JobFlow execution requires a committed claim")
        workflow, job, version = self._execution.load_job()
        self.state.workflow = workflow
        self.state.job = job
        self.state.state_version = version
        self.state.routing_decision = None

    @listen(or_(initialize, "continue_job"))
    def select_step(self) -> RoutingDecision:
        workflow, job = self.state.workflow, self.state.job
        if workflow is None or job is None:
            raise ValueError("JobFlow is not initialized")

        decision = self.determine_eligible_step(workflow, job)
        if decision.status == "ready" and job.status != "running":
            raise ValueError("Only a running Job can execute a Step")
        self.state.routing_decision = decision
        return decision

    @router(select_step)
    def route_step(self) -> Literal["step_ready", "finish_job"]:
        decision = self.state.routing_decision
        if decision is None:
            raise ValueError("Routing decision is required")
        return "step_ready" if decision.status == "ready" else "finish_job"

    @listen("step_ready")
    def execute_step(self) -> int:
        decision = self.state.routing_decision
        job, version = self.state.job, self.state.state_version
        if (self._execution is None or job is None or version is None or decision is None
                or decision.status != "ready" or decision.step is None):
            raise ValueError("No eligible Step to execute")

        committed = self._execution.execute(decision.step, version)
        updated = next((item for item in committed.state_data.jobs if item.id == job.id), None)
        if (updated is None or updated.workflow_id != job.workflow_id
                or committed.state_version <= version):
            raise ValueError("Invalid committed Job progress")
        self.state.job = updated
        self.state.state_version = committed.state_version
        self.state.routing_decision = None
        return committed.state_version

    @router(execute_step)
    def route_result(self) -> Literal["continue_job", "finish_job"]:
        job = self.state.job
        if job is None:
            raise ValueError("Job progress is required")
        return "continue_job" if job.status == "running" else "finish_job"

    @listen("finish_job")
    def finish(self) -> JobResult:
        job, version = self.state.job, self.state.state_version
        if self.state.workflow is None or job is None or version is None:
            raise ValueError("JobFlow is not initialized")
        decision = self.determine_eligible_step(self.state.workflow, job)
        if decision.status == "ready":
            raise ValueError("Cannot finish while a Step is ready")

        # Never manufacture a stopping result by editing an in-memory copy.
        # A running Step or inconsistent summary needs inspection.
        status = decision.status
        if status != job.status or decision.job_outcome != job.outcome:
            status = "recovery_required"
        return JobResult(status=status, job=job.model_copy(deep=True), state_version=version)

    def resolve_transition(
        self,
        workflow: WorkflowDefinition,
        step_key: str,
        outcome: str | None = None,
    ) -> str:

        return workflow.resolve_transition(step_key, outcome)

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
