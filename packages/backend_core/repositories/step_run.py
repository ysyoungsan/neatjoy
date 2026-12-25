
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.schemas.errors import ErrorData
from backend_core.schemas.statuses import ExecutionPurpose
from backend_core.schemas.workflow import StepResult

from backend_core.db.models.ticket import Ticket
from backend_core.db.models.state import State
from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow
from .job_attempt import ClaimedJobAttempt
from .job_output import JobOutputRepository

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

    def __init__(self, session: Session):
        self._session = session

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

        # Only a normal execution lease can start or finalise normal Steps.
        # Use the freshly locked JobAttempt, never a caller-supplied purpose.
        if attempt.purpose != "execution":
            raise ValueError("JobAttempt purpose is not execution")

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
        return self._start_locked_step_run(
            state=state, state_data=state_data, job_index=job_index, step_index=step_index,
            job_attempt_id=job_attempt_id, now=now,
        )

    def _add_running_step_run(
        self, *, job_id: UUID, step_key: str, job_attempt_id: UUID,
        now: datetime, step_run_id: UUID | None = None,
    ) -> StepRun:
        """Shared insertion; the caller controls State selection and flushing."""
        run = StepRun(
            id=step_run_id, job_attempt_id=job_attempt_id, step_key=step_key,
            status="running", outcome=None, operation_key=f"{job_id}:{step_key}",
            started_at=now, ended_at=None, error_json=None,
        )
        self._session.add(run)
        return run

    def _start_locked_step_run(
        self, *, state: State, state_data: StateData, job_index: int, step_index: int,
        job_attempt_id: UUID, now: datetime, step_run_id: UUID | None = None,
    ) -> StartedStepRun:
        """Shared normal-execution insertion and State selection."""
        session = self._session
        job = state_data.jobs[job_index]
        key = job.steps[step_index].key
        new_version = state.version + 1
        run = self._add_running_step_run(
            job_id=job.id, step_key=key, job_attempt_id=job_attempt_id,
            now=now, step_run_id=step_run_id,
        )
        if step_run_id is None:
            # Normal start uses the database-generated ID. Recovery uses a
            # preallocated ID to make uncertain commits investigable.
            session.flush()
        data = state_data.model_dump(mode="json")
        data["jobs"][job_index]["steps"][step_index].update(
            status="running", step_run_id=str(run.id), outcome=None,
        )
        updated = StateData.model_validate(data)
        state.data = updated.model_dump(mode="json")
        state.version = new_version
        session.flush()
        return StartedStepRun(run.id, run.operation_key, new_version, updated)

    def stage_retried_step_run(
        self, *, state: State, source: StepRun, claim: ClaimedJobAttempt,
        step_run_id: UUID, started_at: datetime,
    ) -> StartedStepRun:
        """Insert a retry StepRun and select it in already-locked State.

        Internal persistence boundary, not standalone authority. The recovery
        coordinator must hold Ticket/State/history locks, verify source lineage,
        policy, replay safety, budget and the matched pending action/block,
        and have flushed the new attempt in this transaction. The supplied
        start time is the new attempt's database-sampled start time. Keep
        the block until the action is authorised; roll back on ANY error.
        """
        index, step_index = self._validate_interrupted_step_start(
            state=state, source=source, claim=claim, step_run_id=step_run_id,
            started_at=started_at, purpose="execution",
        )
        return self._start_locked_step_run(
            state=state, state_data=claim.state_data, job_index=index, step_index=step_index,
            job_attempt_id=claim.job_attempt_id, now=started_at, step_run_id=step_run_id,
        )

    def stage_reconciliation_step_run(
        self, *, state: State, source: StepRun, claim: ClaimedJobAttempt,
        step_run_id: UUID, started_at: datetime,
    ) -> StartedStepRun:
        """Insert a separate reconciliation probe without selecting it in State.

        Internal write boundary with the same locked lineage preconditions as
        retry staging, but requires a reconciliation-purpose claim. The new
        StepRun identifies the same logical operation, not a replay of it.
        State still selects the failed normal source; its data and version
        remain unchanged. The coordinator must authorise the action and retain
        the matched block in this transaction. Roll back on ANY error.
        """
        self._validate_interrupted_step_start(
            state=state, source=source, claim=claim, step_run_id=step_run_id,
            started_at=started_at, purpose="reconciliation",
        )
        run = self._add_running_step_run(
            job_id=claim.job_id, step_key=source.step_key,
            job_attempt_id=claim.job_attempt_id, now=started_at, step_run_id=step_run_id,
        )
        self._session.flush()
        return StartedStepRun(run.id, run.operation_key, claim.state_version, claim.state_data)

    def _validate_interrupted_step_start(
        self, *, state: State, source: StepRun, claim: ClaimedJobAttempt,
        step_run_id: UUID, started_at: datetime, purpose: ExecutionPurpose,
    ) -> tuple[int, int]:
        """Common local write guards for retry and first reconciliation."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(step_run_id, UUID):
            raise TypeError("step_run_id must be a UUID")
        label = "Reconciliation" if purpose == "reconciliation" else "Step retry"
        if claim.purpose != purpose:
            raise ValueError(f"{label} requires a {purpose}-purpose claim")
        if (state.version != claim.state_version
                or StateData.model_validate(state.data) != claim.state_data):
            raise ValueError(f"{label} State snapshot mismatch")
        data = claim.state_data
        index = next((i for i, job in enumerate(data.jobs) if job.id == claim.job_id), None)
        if data.ticket.status != "in_progress" or index is None or data.jobs[index].status != "running":
            raise ValueError(f"{label} requires a running Job on an in-progress Ticket")
        running = [(i, step) for i, step in enumerate(data.jobs[index].steps) if step.status == "running"]
        if (len(running) != 1 or running[0][1].step_run_id != source.id
                or running[0][1].key != source.step_key):
            raise ValueError(f"{label} source does not match the selected running Step")
        if (source.status != "failed" or source.ended_at is None or source.outcome is not None
                or source.operation_key != f"{claim.job_id}:{source.step_key}"
                or source.job_attempt_id == claim.job_attempt_id or source.id == step_run_id
                or not source.started_at <= source.ended_at <= started_at < claim.lease_expires_at):
            raise ValueError(f"Invalid source StepRun or replacement lease for {label}")
        if any(step.step_run_id == step_run_id for job in data.jobs for step in job.steps):
            raise ValueError(f"{label} requires a fresh StepRun ID")
        return index, running[0][0]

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

        # 3. Update logical State progress.
        updated_state = self._stage_state_update(
            staged,
            output_ids,
        )

        # 4. Flush all remaining database changes.
        self._session.flush()

        return FinalisedStepRun(
            state_version=staged.state.version,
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

        # Only a normal execution lease can start or finalise normal Steps.
        # Use the freshly locked JobAttempt, never a caller-supplied purpose.
        if attempt.purpose != "execution":
            raise ValueError("JobAttempt purpose is not execution")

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


    def _stage_state_update(
        self,
        staged: StagedStepRun,
        output_ids: dict[str, UUID],
    ) -> StateData:
        """Stage logical progress and output selections without committing."""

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
        updated_state = StateData.model_validate(data)

        updated_data = updated_state.model_dump(
            mode="json"
        )

        # 9. Stage database changes.
        state.data = updated_data
        state.version += 1

        return updated_state

    
