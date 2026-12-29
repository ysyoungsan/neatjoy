"""Read-only recovery discovery and Ticket-scoped repair in the caller's transaction."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock

from .execution_block import ExecutionBlockRepository
from .job_attempt import FinalisedJobAttempt
from .state import StateRepository


@dataclass(frozen=True)
class RecoveryCandidate:
    """An identity to recheck under the Ticket lock before any repair."""

    ticket_id: UUID
    kind: Literal["expired_attempt", "retry", "reconcile"]
    job_attempt_id: UUID | None = None
    block_id: UUID | None = None


@dataclass(frozen=True)
class RecoveryDiscoveryPage:
    candidates: tuple[RecoveryCandidate, ...]
    next_after_ticket_id: UUID | None


class RecoveryRepository:
    """Load facts, not recovery decisions.

    Discovery reserves nothing. For assessment and repair the caller must
    already hold the Ticket lock in a clean transaction.
    Read the latest immutable State, then lock Attempts and relevant
    StepRuns in stable order. The Ticket lock serialises State appends.
    Only a validated recovery transition may stage an execution-history
    update. The caller owns commit and rollback.
    """

    def __init__(self, session: Session):
        self._session = session

    def discover_candidates(
        self, *, limit: int, after_ticket_id: UUID | None = None,
    ) -> RecoveryDiscoveryPage:
        """Inspect a page in Ticket ID order. Even an empty page can have a cursor."""
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if after_ticket_id is not None and not isinstance(after_ticket_id, UUID):
            raise TypeError("after_ticket_id must be a UUID")
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

        # One row per Ticket. If history is inconsistent, any live lease wins.
        # Assessment checks the full history before it can close an Attempt.
        owner = (
            select(JobAttempt.id).join(Job, Job.id == JobAttempt.job_id)
            .where(Job.ticket_id == Ticket.id, JobAttempt.status == "running", JobAttempt.ended_at.is_(None))
            .order_by(JobAttempt.lease_expires_at.desc(), JobAttempt.id)
            .limit(1).correlate(Ticket).scalar_subquery()
        )
        latest_status = (
            select(State.data["ticket"]["status"].as_string()).where(State.ticket_id == Ticket.id)
            .order_by(State.version.desc()).limit(1).correlate(Ticket).scalar_subquery()
        )
        now = func.statement_timestamp()
        # An expired Attempt can still need cleanup after a saved terminal result.
        expired = Ticket.execution_block.is_(None) & (JobAttempt.lease_expires_at <= now)
        automatic_block = (
            JobAttempt.id.is_(None)
            & Ticket.execution_block["policy"].as_string().in_(("retry", "reconcile"))
            & latest_status.in_(("open", "in_progress"))
        )
        query = (
            select(
                Ticket.id.label("ticket_id"), JobAttempt.id.label("job_attempt_id"),
                Ticket.execution_block, now.label("db_time"),
            )
            .select_from(Ticket).outerjoin(JobAttempt, JobAttempt.id == owner)
            .where(or_(expired, automatic_block))
            .order_by(Ticket.id).limit(limit + 1)
        )
        if after_ticket_id is not None:
            query = query.where(Ticket.id > after_ticket_id)
        with self._session.no_autoflush:
            rows = self._session.execute(query).all()

        candidates = []
        for row in rows[:limit]:
            if row.job_attempt_id is not None:
                candidates.append(RecoveryCandidate(
                    row.ticket_id, "expired_attempt", job_attempt_id=row.job_attempt_id,
                ))
                continue

            # Validate JSON before comparing timestamps. A malformed block must
            # stay in place without aborting discovery for unrelated Tickets.
            try:
                block = ExecutionBlock.model_validate(row.execution_block)
            except (ValidationError, OverflowError):
                continue
            if block.policy == "manual" or block.id is None or (block.not_before or block.created_at) > row.db_time:
                continue
            candidates.append(RecoveryCandidate(row.ticket_id, block.policy, block_id=block.id))

        cursor = rows[limit - 1].ticket_id if len(rows) > limit else None
        return RecoveryDiscoveryPage(tuple(candidates), cursor)

    def load_plan(self, ticket_id: UUID) -> tuple[State | None, dict[UUID, UUID]]:
        state = StateRepository(self._session).latest(ticket_id)
        rows = self._session.execute(
            select(Job.id, Job.workflow_id).where(Job.ticket_id == ticket_id)
        ).all()
        return state, {row.id: row.workflow_id for row in rows}

    def load_workflows(self, workflow_ids: set[UUID]) -> dict[UUID, dict]:
        rows = self._session.execute(
            select(Workflow.id, Workflow.definition).where(Workflow.id.in_(workflow_ids))
        ).all()
        return {row.id: row.definition for row in rows}

    def load_history(
        self, job_ids: set[UUID], selected_run_ids: set[UUID],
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

        The caller MUST hold the Ticket, Attempt and relevant StepRun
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

        Caller MUST hold the Ticket, Attempt and relevant StepRun
        locks, and verify the Job is running with an idle next Step and no
        unfinished StepRun. The block identifies the next idle Step.
        Flush the block and expired Attempt together.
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

        The caller MUST hold the Ticket, Attempt and StepRun locks
        from a fresh inspection, verify the source is selected in running
        logical progress and preserve all ended StepRuns. The block keeps
        the interrupted Step unresolved until its effects can be verified.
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
        # Validate the expired lease again before changing any history.
        if (
            attempt.status != "running" or attempt.ended_at is not None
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
