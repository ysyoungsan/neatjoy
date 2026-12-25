"""Ticket-scoped recovery persistence in the caller's transaction."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock

from .execution_block import ExecutionBlockRepository
from .job_attempt import FinalisedJobAttempt


class RecoveryRepository:
    """Load facts, not recovery decisions.

    The caller must already hold the Ticket lock in a clean transaction.
    Jobs and published Workflow definitions are immutable. Lock State, then
    Attempts, then relevant StepRuns in stable order. Queries do not write.
    Only a validated recovery transition may stage an execution-history
    update. The caller owns commit and rollback.
    """

    def __init__(self, session: Session):
        self._session = session

    def load_plan(self, ticket_id: UUID) -> tuple[State | None, dict[UUID, UUID]]:
        state = self._session.scalar(
            select(State).where(State.ticket_id == ticket_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        jobs = dict(self._session.execute(
            select(Job.id, Job.workflow_id).where(Job.ticket_id == ticket_id)
        ).all())
        return state, jobs

    def load_workflows(self, workflow_ids: set[UUID]) -> dict[UUID, dict]:
        return dict(self._session.execute(
            select(Workflow.id, Workflow.definition).where(Workflow.id.in_(workflow_ids))
        ).all())

    def load_job_workflow(self, ticket_id: UUID, job_id: UUID) -> dict | None:
        """Read the immutable pinned definition for a Job in this Ticket.

        The caller already holds the Ticket lock. Unlike load_plan, this
        budget lookup needs neither State nor the other Jobs' definitions.
        A missing or cross-Ticket Job cannot supply a recovery policy.
        """
        return self._session.scalar(
            select(Workflow.definition)
            .join(Job, Job.workflow_id == Workflow.id)
            .where(Job.ticket_id == ticket_id, Job.id == job_id)
        )

    def load_history(
        self, job_ids: set[UUID], selected_run_ids: set[UUID],
        *, full_history_job_id: UUID | None = None,
    ) -> tuple[list[JobAttempt], list[StepRun], datetime]:
        # Read Attempts across the whole Ticket, including ended ones. The
        # history is needed to validate selected runs and detect idle Jobs
        # with prior claims. A lease expiry is not a filter on conflicts.
        attempts = list(self._session.scalars(
            select(JobAttempt).where(JobAttempt.job_id.in_(job_ids))
            .order_by(JobAttempt.id).with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        ).all())
        attempt_ids = {attempt.id for attempt in attempts}
        history_attempt_ids = {
            attempt.id for attempt in attempts
            if attempt.status == "running" or attempt.ended_at is None
        }
        # Blocked recovery authorisation needs ALL historical runs of its Job,
        # not just selected runs. An unselected run of an idle Step makes
        # ordinary continuation unsafe; Step retry must also inspect earlier
        # executions of the interrupted Step.
        if full_history_job_id is not None:
            history_attempt_ids.update(
                attempt.id for attempt in attempts if attempt.job_id == full_history_job_id
            )
        # Avoid loading unrelated historical StepRuns: selected lineage,
        # unfinished runs anywhere on the Ticket and the current Attempt's
        # complete history suffice for this assessment stage.
        runs = list(self._session.scalars(
            select(StepRun).where(
                StepRun.job_attempt_id.in_(attempt_ids),
                or_(
                    StepRun.id.in_(selected_run_ids),
                    StepRun.status == "running", StepRun.ended_at.is_(None),
                    StepRun.job_attempt_id.in_(history_attempt_ids),
                ),
            ).order_by(StepRun.id).with_for_update(of=StepRun)
            .execution_options(populate_existing=True)
        ).all()) if attempts else []
        # Use the database clock only after the relevant locks are obtained.
        now = self._session.scalar(select(func.clock_timestamp()))
        return attempts, runs, now

    def stage_expired_attempt_finalisation(
        self,
        attempt: JobAttempt,
        *,
        runs: tuple[StepRun, ...],
        ended_at: datetime,
        error: ErrorData,
    ) -> FinalisedJobAttempt:
        """Persist cleanup authorised by a fresh, locked recovery inspection.

        The caller MUST hold the Ticket, State, Attempt and relevant StepRun
        locks, verify the block is absent, and establish that the Job's saved
        stopping result belongs to this expired normal Attempt. The supplied
        rows and ended_at must come from load_history in this transaction.
        This write boundary does not establish recovery authority by itself.
        """
        error_json, _ = self._validate_expired_attempt_end(
            attempt, runs=runs, ended_at=ended_at, error=error,
            stopping_point=True,
        )
        return self._close_expired_attempt(attempt, ended_at, error_json)

    def stage_expired_attempt_without_running_step(
        self,
        attempt: JobAttempt,
        *,
        ticket_id: UUID,
        runs: tuple[StepRun, ...],
        ended_at: datetime,
        block: ExecutionBlock,
    ) -> FinalisedJobAttempt:
        """Close an expired Attempt at a Step boundary and establish its block.

        Caller MUST hold the Ticket, State, Attempt and relevant StepRun
        locks, and verify the Job is running with an idle next Step and no
        unfinished StepRun. The block is manual or retry, never authority to
        execute. For a retry block the coordinator MUST persist its matching
        pending job_reclaim RecoveryAction in this same transaction before
        commit. Its step_key identifies the next idle Step; there is no source
        StepRun. Flush the block and expired Attempt together; roll back the
        whole transaction on any later scheduling error.
        """
        if not isinstance(block, ExecutionBlock):
            raise TypeError("block must be ExecutionBlock")
        if (block.policy not in ("manual", "retry") or block.job_id != attempt.job_id
                or block.step_key is None or block.source_step_run_id is not None
                or block.created_at != ended_at):
            raise ValueError("Invalid execution block for expired attempt without running Step")
        error_json, _ = self._validate_expired_attempt_end(
            attempt, runs=runs, ended_at=ended_at, error=block.error,
            stopping_point=False,
        )
        # Reuse the block repository's locked non-overwrite guard. Stage the
        # block first; never leave a closed Attempt without a durable guard.
        ExecutionBlockRepository(self._session).stage_execution_block(ticket_id, block)
        return self._close_expired_attempt(attempt, ended_at, error_json)

    def stage_expired_attempt_with_running_step(
        self,
        attempt: JobAttempt,
        *,
        ticket_id: UUID,
        runs: tuple[StepRun, ...],
        ended_at: datetime,
        block: ExecutionBlock,
    ) -> FinalisedJobAttempt:
        """Close an expired Attempt and its one unfinished StepRun atomically.

        The caller MUST hold the Ticket, State, Attempt and StepRun locks
        from a fresh inspection, verify the source is selected in running
        logical progress, and derive the block policy from the pinned Step.
        For a retry or reconcile block the coordinator MUST establish the
        corresponding scheduling eligibility and persist a matching pending
        step_retry or reconciliation RecoveryAction in this same transaction
        before commit. Roll back the entire transition on any scheduling
        error. The repository validates local write conditions, not replay
        safety or the outcome of external business effects.
        Preserve State and all ended StepRuns. The block deliberately keeps
        the logical Step unresolved even though its old execution failed.
        """
        if not isinstance(block, ExecutionBlock):
            raise TypeError("block must be ExecutionBlock")
        if (block.policy not in ("manual", "retry", "reconcile") or block.job_id != attempt.job_id
                or block.step_key is None or block.source_step_run_id is None
                or block.created_at != ended_at):
            raise ValueError("Invalid execution block for expired attempt with running Step")
        error_json, source_run = self._validate_expired_attempt_end(
            attempt, runs=runs, ended_at=ended_at, error=block.error,
            stopping_point=False, source_step_run_id=block.source_step_run_id,
        )
        if (source_run is None or source_run.step_key != block.step_key
                or source_run.operation_key != f"{attempt.job_id}:{block.step_key}"):
            raise ValueError("Execution block does not match the unfinished StepRun")

        # Stage the guard before touching history. The block repository
        # rechecks the locked Ticket and refuses any existing block.
        ExecutionBlockRepository(self._session).stage_execution_block(ticket_id, block)
        source_run.status = "failed"
        source_run.ended_at = ended_at
        source_run.error_json = dict(error_json)
        return self._close_expired_attempt(attempt, ended_at, error_json)

    def _validate_expired_attempt_end(
        self,
        attempt: JobAttempt,
        *,
        runs: tuple[StepRun, ...],
        ended_at: datetime,
        error: ErrorData,
        stopping_point: bool,
        source_step_run_id: UUID | None = None,
    ) -> tuple[dict, StepRun | None]:
        """Validate the expired Attempt and its history before any writes.

        A source ID permits exactly one matching unfinished StepRun. The
        remaining history must already be ended (completed only for an
        unresolved Job). Return that source alongside independent diagnostics.
        """
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        # Local write preconditions protect against accidental use with a live,
        # already-ended or reconciliation Attempt. Assessment owns the full
        # cross-record validation; do not query or replay the Workflow again.
        if (
            attempt.status != "running" or attempt.ended_at is not None
            or attempt.purpose != "execution"
            or attempt.lease_expires_at is None
            or attempt.lease_expires_at > ended_at
        ):
            raise ValueError("JobAttempt is not an expired normal execution")
        current_runs = [run for run in runs if run.job_attempt_id == attempt.id]
        source_run = None
        if source_step_run_id is not None:
            matches = [run for run in current_runs if run.id == source_step_run_id]
            if len(matches) != 1:
                raise ValueError("Expected exactly one matching unfinished StepRun")
            source_run = matches[0]
            if (source_run.status != "running" or source_run.ended_at is not None
                    or source_run.outcome is not None or source_run.error_json is not None):
                raise ValueError("Source StepRun is not an unfinished execution")

        ended_runs = [run for run in current_runs if run is not source_run]
        if (stopping_point and not current_runs) or any(
            run.status not in ("completed", "yielded", "failed") or run.ended_at is None
            for run in ended_runs
        ):
            raise ValueError("JobAttempt has missing or unfinished StepRun history")
        if not stopping_point and any(run.status != "completed" for run in ended_runs):
            raise ValueError("Unresolved Job requires completed StepRun history before the interrupted Step")
        if ended_at < attempt.started_at or any(
            run.started_at < attempt.started_at or run.started_at > ended_at
            or (run.ended_at is not None and (
                run.ended_at < run.started_at or run.ended_at > ended_at
            ))
            for run in current_runs
        ):
            raise ValueError("JobAttempt end time conflicts with execution history")
        error_json = ErrorData.model_validate(error.model_dump(mode="python")).model_dump(mode="json")
        if error_json["code"] != "lease_expired":
            raise ValueError("Expired attempt finalisation requires lease_expired diagnostics")

        return error_json, source_run

    def _close_expired_attempt(
        self, attempt: JobAttempt, ended_at: datetime, error_json: dict,
    ) -> FinalisedJobAttempt:
        # Abandoned execution is failed. The caller has staged any required
        # block and unfinished-run closure; flush the entire transition once.
        # Logical progress and output selections are never changed here.
        attempt.status = "failed"
        attempt.ended_at = ended_at
        attempt.error_json = error_json
        self._session.flush()
        return FinalisedJobAttempt(
            job_attempt_id=attempt.id, job_id=attempt.job_id,
            status="failed", ended_at=ended_at,
        )
