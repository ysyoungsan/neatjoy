
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.queue_message import MESSAGE_SCHEMA_VERSION, InputRequestMessage
from backend_core.schemas.workflow import StepResult

from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.state import State
from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow
from .job_output import JobOutputRepository
from .pgmq import PgmqRepository
from .state import StateRepository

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


@dataclass(frozen=True)
class FinalisedStepRun:
    state_version: int
    state_data: StateData


class StepRunRepository:
    """Manages persistent Step execution records."""

    def __init__(self, session: Session, *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self._session = session
        self._messaging = messaging
        self._states = StateRepository(session, messaging=messaging)

    def _lock_unblocked_ticket(self, ticket_id: UUID) -> None:
        """Lock the Ticket and reject normal execution while a block exists.

        Read a SQL boolean, not the JSONB payload or a cached ORM object.
        Only SQL NULL is unblocked; even malformed non-null JSON must block.
        The caller holds this lock until its transaction ends.
        """
        has_block = self._session.scalar(
            select(Ticket.execution_block.is_not(None))
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )

        if has_block is None:
            raise LookupError("Ticket not found")

        if has_block:
            raise ValueError("Ticket execution is blocked")

    def request_input(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str, question: str,
    ) -> UUID:
        """Save one question per active input StepRun and notify Flask in the same transaction."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("A question is required")

        self._lock_unblocked_ticket(ticket_id)
        row = self._session.execute(
            select(Workflow.definition, StepRun.step_key, InputRequest.id.label("request_id"), InputRequest.question)
            .select_from(Job).join(Workflow, Workflow.id == Job.workflow_id)
            .join(JobAttempt, JobAttempt.job_id == Job.id).join(StepRun, StepRun.job_attempt_id == JobAttempt.id)
            .outerjoin(InputRequest, InputRequest.step_run_id == StepRun.id)
            .where(
                Job.ticket_id == ticket_id, JobAttempt.status == "running",
                JobAttempt.lease_expires_at > func.clock_timestamp(), StepRun.status == "running",
                StepRun.id == step_run_id, StepRun.operation_key == operation_key,
            )
        ).one_or_none()
        if row is None:
            raise ValueError("An active StepRun is required")
        workflow = WorkflowDefinition.model_validate(row.definition)
        if not any(step.key == row.step_key and step.type == "input_request" for step in workflow.steps):
            raise ValueError("An input request Step is required")
        if row.request_id is not None:
            if row.question != question:
                raise ValueError("StepRun already has a different question")
            return row.request_id

        request = InputRequest(step_run_id=step_run_id, question=question)
        self._session.add(request)
        self._session.flush()
        PgmqRepository(self._session, self._messaging).send(
            self._messaging.events_queue,
            InputRequestMessage(
                schema_version=MESSAGE_SCHEMA_VERSION, message_type="input_request",
                ticket_id=ticket_id, input_request_id=request.id,
            ),
        )
        return request.id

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
        self._lock_unblocked_ticket(ticket_id)

        # 2. Read current progress under the Ticket lock.
        state = self._states.require_current(ticket_id, expected_state_version)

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

        if state_data.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")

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

        previous_jobs = state_data.jobs[:job_index]
        if any(
            previous.status != "completed"
            for previous in previous_jobs
        ):
            raise ValueError("Previous Jobs are not completed")

        # Completion records successful processing, not permission to
        # advance after a terminal business decline.
        if any(previous.outcome == "declined" for previous in previous_jobs):
            raise ValueError("Previous Job has declined outcome")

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

        # 7. Insert the running StepRun and select it in State.
        run = StepRun(
            job_attempt_id=job_attempt_id, step_key=step.key,
            status="running", outcome=None, operation_key=f"{job_id}:{step.key}",
            started_at=now, ended_at=None, error_json=None,
        )
        session.add(run)
        session.flush()
        data = state_data.model_dump(mode="json")
        data["jobs"][job_index]["steps"][step_index].update(
            status="running", step_run_id=str(run.id), outcome=None,
        )
        updated = StateData.model_validate(data)
        snapshot = self._states.stage_next(state, updated)
        session.flush()
        return StartedStepRun(run.id, run.operation_key, snapshot.version, updated)

    def finalise_step_run(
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
        error: ErrorData | None = None,
    ) -> FinalisedStepRun:
        """Finalise a StepRun within the caller's transaction.

        The caller must commit on success or roll back on error.
        A failed result requires ErrorData; other results must omit it.
        This is normal finalisation, not recovery of an uncertain operation.
        """

        # 1. Validate ownership and finalise execution records.
        staged = self._stage_step_run_finalisation(
            ticket_id=ticket_id,
            job_id=job_id,
            job_attempt_id=job_attempt_id,
            lease_token=lease_token,
            expected_state_version=expected_state_version,
            step_run_id=step_run_id,
            result=result,
            resolve_transition=resolve_transition,
            error=error,
        )

        # 2. Create or reuse JobOutputs.
        output_repository = JobOutputRepository(
            self._session
        )

        output_ids = output_repository.stage_outputs(
            staged
        )

        # 3. Append logical progress with the selected output IDs.
        updated_state = self._build_next_state(staged, output_ids)
        snapshot = self._states.stage_next(staged.state, updated_state)

        # 4. Flush all remaining database changes.
        self._session.flush()

        return FinalisedStepRun(
            state_version=snapshot.version,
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
        error: ErrorData | None = None,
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

        if error is not None and result.status != "failed":
            raise ValueError(
                "ErrorData is only allowed for failed steps"
            )

        if result.status == "failed" and result.outputs:
            raise ValueError(
                "Failed steps cannot produce outputs"
            )

        if result.status == "failed" and error is None:
            raise ValueError("Failed steps require ErrorData")

        # Validate and serialise before acquiring locks or staging writes.
        # Revalidate fields because model_copy(update=...) can bypass validation.
        error_json = None
        if error is not None:
            if not isinstance(error, ErrorData):
                raise TypeError("error must be ErrorData")

            validated_error = ErrorData.model_validate(
                error.model_dump(mode="python")
            )
            error_json = validated_error.model_dump(mode="json")

        # 2. Lock Ticket.
        self._lock_unblocked_ticket(ticket_id)

        # 3. Read current progress under the Ticket lock.
        state = self._states.require_current(ticket_id, expected_state_version)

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

        if state_data.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")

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

        previous_jobs = state_data.jobs[:job_index]
        if any(
            previous.status != "completed"
            for previous in previous_jobs
        ):
            raise ValueError("Previous Jobs are not completed")

        # Completion records successful processing, not permission to
        # advance after a terminal business decline.
        if any(previous.outcome == "declined" for previous in previous_jobs):
            raise ValueError("Previous Job has declined outcome")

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
        step_run.error_json = error_json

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


    def _build_next_state(
        self,
        staged: StagedStepRun,
        output_ids: dict[str, UUID],
    ) -> StateData:
        """Build the next complete snapshot without changing the source."""

        if not self._session.in_transaction():
            raise RuntimeError(
                "An active transaction is required"
            )

        state = staged.state
        run = staged.step_run
        result = staged.result

        # 1. Verify the original State snapshot.
        if StateData.model_validate(state.data) != staged.state_data:
            raise ValueError(
                "Staged State snapshot mismatch"
            )

        job = staged.state_data.jobs[staged.job_index]
        progress = job.steps[staged.step_index]

        expected_run_status = {
            "completed": "completed",
            "waiting": "yielded",
            "failed": "failed",
        }[result.status]

        # 2. Verify execution consistency.
        if (
            job.status != "running"
            or progress.status != "running"
            or progress.step_run_id != run.id
            or progress.key != run.step_key
            or progress.key != staged.step_definition.key
            or run.status != expected_run_status
            or run.outcome != result.outcome
            or run.ended_at is None
        ):
            raise ValueError("Invalid staged StepRun")

        return self.project_result(staged, output_ids)

    @staticmethod
    def project_result(staged: StagedStepRun, output_ids: dict[str, UUID]) -> StateData:
        """Project a normal result or a verified completion without editing execution history."""
        result, run = staged.result, staged.step_run
        # 3. Validate output selections.
        if set(output_ids) != set(result.outputs):
            raise ValueError(
                "Output selection keys do not match result"
            )

        if any(
            not isinstance(value, UUID)
            for value in output_ids.values()
        ):
            raise ValueError(
                "Output selections must be UUIDs"
            )

        # 4. Prepare a working copy of State.
        data = staged.state_data.model_dump(mode="json")

        job_data = data["jobs"][staged.job_index]
        steps = job_data["steps"]
        index = staged.step_index
        target = staged.target

        # 5. Update Step progress.
        steps[index].update(
            status=result.status,
            step_run_id=str(run.id),
            outcome=result.outcome,
        )

        # 6. Update Job progress. Match JobFlow's status/outcome contract.
        job_data["outcome"] = None

        if result.status != "completed":

            if target is not None:
                raise ValueError(
                    "Unfinished Step cannot have a transition"
                )

            job_data["status"] = result.status

        elif target == "$declined":
            # A terminal business decline is successful execution.
            # Preserve the precise business outcome on the Step/StepRun,
            # including the original key in older pinned Workflows.
            job_data["status"] = "completed"
            job_data["outcome"] = "declined"

            # The unexecuted suffix remains idle or skipped, just as in
            # JobFlow. Never silently accept an already executed suffix.
            for remaining in steps[index + 1:]:
                if remaining["status"] not in ("idle", "skipped"):
                    raise ValueError(
                        f"Cannot decline after executed step: {remaining['key']}"
                    )

        else:
            if target == "$completed":
                job_data["status"] = "completed"
                next_index = len(steps)

            else:
                keys = [
                    item["key"] for item in steps
                ]

                if target not in keys:
                    raise ValueError(
                        "Unknown resolved transition destination"
                    )

                next_index = keys.index(target)

                if next_index <= index:
                    raise ValueError(
                        "Transition must point forward"
                    )

                if steps[next_index]["status"] != "idle":
                    raise ValueError(
                        "Next Step is not idle"
                    )

                job_data["status"] = "running"

            # Mark bypassed Steps as skipped.
            for skipped in steps[index + 1:next_index]:

                if skipped["status"] not in ("idle", "skipped"):
                    raise ValueError(
                        f"Cannot skip executed step: {skipped['key']}"
                    )

                skipped.update(
                    status="skipped",
                    step_run_id=None,
                    outcome=None,
                )

        # 7. Merge new or reused JobOutput references.
        data["outputs"].update({
            key: str(output_id)
            for key, output_id in output_ids.items()
        })

        # 8. Validate the entire updated State.
        return StateData.model_validate(data)
