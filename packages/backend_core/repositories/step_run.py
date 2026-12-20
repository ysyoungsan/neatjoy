
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from copy import deepcopy

from backend_core.schemas.workflow import StepResult

from backend_core.db.models.ticket import Ticket
from backend_core.db.models.state import State
from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow

from backend_core.schemas.state import (
    StateData,
    JobProgress,
)

from backend_core.schemas.workflow import (
    StepDefinition,
    WorkflowDefinition,
)


ReadyStepSelector = Callable[
    [WorkflowDefinition, JobProgress],
    str | None,
]


TransitionResolver = Callable[
    [WorkflowDefinition, str, str | None],
    str,
]


@dataclass(frozen=True)
class StartedStepRun:
    step_run_id: UUID
    operation_key: str
    state_version: int
    state_data: StateData


@dataclass(frozen=True)
class StagedStepRun:
    step_run: StepRun
    state: State
    state_data: StateData
    job_index: int
    step_index: int
    target: str | None
    result: StepResult
    step_definition: StepDefinition


class StepRunRepository:
    """Manages persistent Step execution records."""

    def __init__(self, session: Session):
        self._session = session

    def start_step_run(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        expected_state_version: int,
        step: StepDefinition,
        select_ready_step: ReadyStepSelector,
    ) -> StartedStepRun:

        session = self._session

        if not session.in_transaction():
            raise RuntimeError(
                "An active transaction is required"
            )

        # 1. Lock Ticket.
        locked_ticket_id = session.scalar(
            select(Ticket.id)
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )

        if locked_ticket_id is None:
            raise LookupError("Ticket not found")

        # 2. Lock State and validate its version.
        state = session.scalar(
            select(State)
            .where(State.ticket_id == ticket_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if state is None:
            raise LookupError("State not found")

        if state.version != expected_state_version:
            raise ValueError("State version mismatch")

        # 3. Lock JobAttempt and verify ownership.
        attempt = session.scalar(
            select(JobAttempt)
            .where(JobAttempt.id == job_attempt_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if attempt is None:
            raise LookupError("JobAttempt not found")

        if attempt.job_id != job_id:
            raise ValueError("JobAttempt ownership mismatch")

        if (
            attempt.status != "running"
            or attempt.ended_at is not None
        ):
            raise ValueError("JobAttempt is not running")

        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")

        # 4. Validate current State.
        state_data = StateData.model_validate(state.data)

        if state_data.ticket.id != ticket_id:
            raise ValueError("State Ticket mismatch")

        if state_data.ticket.status != "open":
            raise ValueError("Ticket is not open")

        job_index = next(
            (
                i for i, job in enumerate(state_data.jobs)
                if job.id == job_id
            ),
            None,
        )

        if job_index is None:
            raise ValueError("Job does not exist in State")

        job = state_data.jobs[job_index]

        if job.status != "running":
            raise ValueError("Job is not running")

        if any(
            previous.status != "completed"
            for previous in state_data.jobs[:job_index]
        ):
            raise ValueError("Previous Jobs are not completed")

        # 5. Validate the pinned Workflow.
        job_record = session.get(Job, job_id)

        if job_record is None:
            raise LookupError("Job not found")

        if job_record.ticket_id != ticket_id:
            raise ValueError("Job Ticket mismatch")

        if job_record.workflow_id != job.workflow_id:
            raise ValueError("Workflow ID mismatch")

        workflow_record = session.get(
            Workflow,
            job.workflow_id,
        )

        if workflow_record is None:
            raise LookupError("Workflow not found")

        workflow = WorkflowDefinition.model_validate(
            workflow_record.definition
        )

        pinned_step = next(
            (
                item for item in workflow.steps
                if item.key == step.key
            ),
            None,
        )

        if pinned_step != step:
            raise ValueError("Step definition mismatch")

        # Reuse JobFlow routing logic.
        if select_ready_step(workflow, job) != step.key:
            raise ValueError("Step is not eligible")

        step_index = next(
            (
                i for i, item in enumerate(job.steps)
                if item.key == step.key
            ),
            None,
        )

        if step_index is None:
            raise ValueError("Step does not exist in State")

        if job.steps[step_index].status != "idle":
            raise ValueError("Step is not idle")

        # 6. Verify lease expiry using database time.
        now = session.scalar(
            select(func.clock_timestamp())
        )

        if (
            attempt.lease_expires_at is None
            or attempt.lease_expires_at <= now
        ):
            raise ValueError("Execution lease has expired")

        # 7. Create StepRun.
        new_version = state.version + 1

        operation_key = f"{job_id}:{step.key}"

        step_run = StepRun(
            job_attempt_id=job_attempt_id,
            step_key=step.key,
            status="running",
            outcome=None,
            operation_key=operation_key,
            started_at=now,
            ended_at=None,
            error_json=None,
        )

        session.add(step_run)
        session.flush()

        # 8. Update logical State progress.
        data = state_data.model_dump(mode="json")

        data["jobs"][job_index]["steps"][step_index].update(
            status="running",
            step_run_id=str(step_run.id),
            outcome=None,
        )

        updated_state = StateData.model_validate(data)

        state.data = updated_state.model_dump(mode="json")
        state.version = new_version

        session.flush()

        return StartedStepRun(
            step_run_id=step_run.id,
            operation_key=operation_key,
            state_version=new_version,
            state_data=updated_state,
        )



    def _stage_step_run_finalisation(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        expected_state_version: int,
        step_run_id: UUID,
        result: StepResult,
        resolve_transition: TransitionResolver,
        error_json: dict | None = None,
    ) -> StagedStepRun:
        """Stage changes inside the atomic finalisation transaction.

        Never commit this operation alone. JobOutput and State must be
        updated in the same transaction by the finalisation coordinator.
        """

        session = self._session

        if not session.in_transaction():
            raise RuntimeError(
                "An active transaction is required"
            )

        # 1. Validate the handler result.
        result = StepResult.model_validate(
            result.model_dump(mode="python")
        )

        if error_json is not None and result.status != "failed":
            raise ValueError(
                "error_json is only allowed for failed steps"
            )

        if result.status == "failed" and result.outputs:
            raise ValueError(
                "Failed steps cannot produce outputs"
            )

        # 2. Lock Ticket.
        locked_ticket_id = session.scalar(
            select(Ticket.id)
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )

        if locked_ticket_id is None:
            raise LookupError("Ticket not found")

        # 3. Lock State and verify version.
        state = session.scalar(
            select(State)
            .where(State.ticket_id == ticket_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if state is None:
            raise LookupError("State not found")

        if state.version != expected_state_version:
            raise ValueError("State version mismatch")

        # 4. Verify JobAttempt ownership.
        attempt = session.scalar(
            select(JobAttempt)
            .where(JobAttempt.id == job_attempt_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if attempt is None:
            raise LookupError("JobAttempt not found")

        if attempt.job_id != job_id:
            raise ValueError("JobAttempt ownership mismatch")

        if attempt.status != "running" or attempt.ended_at is not None:
            raise ValueError("JobAttempt is not running")

        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")

        # 5. Lock and validate StepRun.
        step_run = session.scalar(
            select(StepRun)
            .where(StepRun.id == step_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if step_run is None:
            raise LookupError("StepRun not found")

        if (
            step_run.id != step_run_id
            or step_run.job_attempt_id != job_attempt_id
        ):
            raise ValueError("StepRun ownership mismatch")

        if (
            step_run.status != "running"
            or step_run.ended_at is not None
        ):
            raise ValueError("StepRun is not running")

        # 6. Validate logical State progress.
        state_data = StateData.model_validate(
            state.data
        )

        if state_data.ticket.id != ticket_id:
            raise ValueError("State Ticket mismatch")

        if state_data.ticket.status != "open":
            raise ValueError("Ticket is not open")

        job_index = next(
            (
                i for i, job in enumerate(state_data.jobs)
                if job.id == job_id
            ),
            None,
        )

        if job_index is None:
            raise ValueError("Job does not exist in State")

        job = state_data.jobs[job_index]

        if job.status != "running":
            raise ValueError("Job is not running")

        if any(
            previous.status != "completed"
            for previous in state_data.jobs[:job_index]
        ):
            raise ValueError("Previous Jobs are not completed")

        running_steps = [
            (i, step)
            for i, step in enumerate(job.steps)
            if step.status == "running"
        ]

        if len(running_steps) != 1:
            raise ValueError(
                "Expected exactly one running Step"
            )

        step_index, progress = running_steps[0]

        if (
            progress.key != step_run.step_key
            or progress.step_run_id != step_run_id
        ):
            raise ValueError("State StepRun mismatch")

        # 7. Validate the pinned Workflow.
        job_record = session.get(
            Job,
            job_id,
            populate_existing=True,
        )

        if job_record is None:
            raise LookupError("Job not found")

        if job_record.ticket_id != ticket_id:
            raise ValueError("Job Ticket mismatch")

        if job_record.workflow_id != job.workflow_id:
            raise ValueError("Workflow ID mismatch")

        workflow_record = session.get(
            Workflow,
            job.workflow_id,
            populate_existing=True,
        )

        if workflow_record is None:
            raise LookupError("Workflow not found")

        workflow = WorkflowDefinition.model_validate(
            workflow_record.definition
        )

        if (
            [step.key for step in workflow.steps]
            != [step.key for step in job.steps]
        ):
            raise ValueError(
                "Workflow and State steps do not match"
            )

        # 8. Validate and resolve the business transition.
        target = None

        if result.status == "completed":
            target = resolve_transition(
                workflow,
                progress.key,
                result.outcome,
            )

        # 9. Verify lease expiry using database time.
        now = session.scalar(
            select(func.clock_timestamp())
        )

        if (
            attempt.lease_expires_at is None
            or attempt.lease_expires_at <= now
        ):
            raise ValueError("Execution lease has expired")

        if now < step_run.started_at:
            raise ValueError(
                "StepRun end time precedes start time"
            )

        # 10. Stage StepRun changes.
        step_run.status = {
            "completed": "completed",
            "waiting": "yielded",
            "failed": "failed",
        }[result.status]

        step_run.outcome = result.outcome
        step_run.ended_at = now
        step_run.error_json = deepcopy(error_json)

        return StagedStepRun(
            step_run=step_run,
            state=state,
            state_data=state_data,
            job_index=job_index,
            step_index=step_index,
            target=target,
            result=result,
            step_definition=workflow.steps[step_index],
        )

    
