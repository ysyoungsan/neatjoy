"""Caller-transaction-owned normal JobAttempt lifecycle operations."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.state import StateData
from backend_core.schemas.statuses import ExecutionPurpose, ExecutionStatus
from backend_core.schemas.workflow import WorkflowDefinition


@dataclass(frozen=True)
class ClaimedJobAttempt:
    job_attempt_id: UUID
    job_id: UUID
    attempt_no: int
    lease_token: UUID
    lease_expires_at: datetime
    state_version: int
    state_data: StateData
    purpose: ExecutionPurpose = "execution"


@dataclass(frozen=True)
class FinalisedJobAttempt:
    job_attempt_id: UUID
    job_id: UUID
    status: ExecutionStatus
    ended_at: datetime


class JobAttemptRepository:
    """Manage durable JobAttempt ownership.

    Supports first execution claims on an initialised, in-progress Ticket,
    normal lease renewal, and normal finalisation after StepRunRepository
    has persisted logical Job progress. The guarded reclaim staging method
    is used only by the recovery coordinator under its retained locks.
    Step retry and reconciliation staging share recovery claim creation;
    waiting resumption remains separate. Reconciliation renewal uses a
    separate guarded staging boundary, never normal renewal or finalisation;
    none of these methods repairs or resets history. Renewal and normal
    finalisation do not advance State.

    All cooperating writers must acquire the Ticket row lock first. The
    caller owns the transaction and must commit before invoking any handler.
    The returned snapshot alone is not authority after commit ambiguity or
    lease loss. Resolve ambiguous commits using the preallocated attempt ID
    and token before taking further action (future recovery service).
    """

    def __init__(self, session: Session):
        self._session = session

    def claim_job(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        worker_id: str,
        expected_state_version: int,
        lease_duration_seconds: int,
    ) -> ClaimedJobAttempt:
        """Claim a Job for its first normal execution; flush, never commit.

        The caller must generate fresh UUIDs for job_attempt_id and
        lease_token before submission and retain them to investigate an
        uncertain commit. Reusing an old claim is not a retry strategy.
        TicketFlow owns Ticket initialisation and the in_progress boundary.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")

        if not isinstance(job_id, UUID):
            raise TypeError("job_id must be a UUID")
        duration = self.validate_claim_request(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id, lease_token=lease_token,
            worker_id=worker_id, expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds,
        )

        # 1. Ticket first. A SQL predicate distinguishes absent row, SQL NULL
        # and any non-null block without depending on JSON or State parsing.
        has_block = session.scalar(
            select(Ticket.execution_block.is_not(None))
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )
        if has_block is None:
            raise LookupError("Ticket not found")
        if has_block:
            raise ValueError("Ticket execution is blocked")

        # 2. State and the caller's optimistic snapshot.
        state = session.scalar(
            select(State).where(State.ticket_id == ticket_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if state is None:
            raise LookupError("State not found")
        if state.version != expected_state_version:
            raise ValueError("State version mismatch")
        progress = StateData.model_validate(state.data)
        if progress.ticket.id != ticket_id:
            raise ValueError("State Ticket mismatch")
        if progress.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")

        index = next((i for i, item in enumerate(progress.jobs) if item.id == job_id), None)
        if index is None:
            raise ValueError("Job does not exist in State")
        job = progress.jobs[index]
        if any(item.status != "completed" for item in progress.jobs[:index]):
            raise ValueError("Previous Jobs are not completed")
        if any(item.outcome == "declined" for item in progress.jobs[:index]):
            raise ValueError("Previous Job has declined outcome")
        if job.status != "idle":
            raise ValueError("Job is not idle; recovery or resumption may be required")
        if any(step.status != "idle" for step in job.steps):
            raise ValueError("First claim requires all Job Steps to be idle")
        if any(step.status in ("running", "waiting", "failed")
               for item in progress.jobs[:index] for step in item.steps):
            raise ValueError("Previous Job has unresolved Step progress")
        future_jobs = progress.jobs[index + 1:]
        if any(item.status != "idle" or any(step.status != "idle" for step in item.steps)
               for item in future_jobs):
            raise ValueError("Later Jobs are not untouched and idle")

        # All persisted Jobs must match the State plan, including siblings.
        # Jobs and Workflow definitions are immutable after initialisation.
        # Use SQL projections rather than cached ORM instances for the plan.
        records = session.execute(
            select(Job.id, Job.workflow_id).where(Job.ticket_id == ticket_id)
            .order_by(Job.id)
        ).all()
        if dict(records) != {item.id: item.workflow_id for item in progress.jobs}:
            raise ValueError("Persisted Jobs do not match State")
        workflow_record = session.get(Workflow, job.workflow_id, populate_existing=True)
        if workflow_record is None:
            raise LookupError("Workflow not found")
        workflow = WorkflowDefinition.model_validate(workflow_record.definition)
        if [step.key for step in workflow.steps] != [step.key for step in job.steps]:
            raise ValueError("Workflow and State steps do not match")
        # For an untouched Job the validated, forward-only definition always
        # starts at its first Step. JobFlow handles later routing.

        # 3. Inspect conflicting Attempts across the whole Ticket. Lock in
        # stable order. Expired running Attempts are still conflicts; do not
        # take over or reinterpret them as safe retries. Any history on an
        # idle current/future Job requires recovery or consistency review.
        job_ids = [item.id for item in progress.jobs]
        unstarted_ids = [item.id for item in progress.jobs[index:]]
        conflicts = session.execute(
            select(JobAttempt.id, JobAttempt.job_id, JobAttempt.status, JobAttempt.ended_at)
            .where(JobAttempt.job_id.in_(job_ids), or_(
                JobAttempt.status == "running", JobAttempt.ended_at.is_(None),
                JobAttempt.job_id.in_(unstarted_ids),
            ))
            .order_by(JobAttempt.id).with_for_update(of=JobAttempt)
        ).all()
        if any(status == "running" or ended_at is None for _, _, status, ended_at in conflicts):
            raise ValueError("Ticket has an unfinished JobAttempt; recovery required")
        if conflicts:
            raise ValueError("Idle Job has existing attempt history; recovery required")

        # Defence against a running StepRun under an already-ended Attempt.
        # This is inconsistent history, not permission for a new claim.
        unfinished_run_id = session.scalar(
            select(StepRun.id)
            .join(JobAttempt, StepRun.job_attempt_id == JobAttempt.id)
            .where(JobAttempt.job_id.in_(job_ids), or_(
                StepRun.status == "running", StepRun.ended_at.is_(None),
            ))
            .order_by(StepRun.id).limit(1).with_for_update(of=StepRun)
        )
        if unfinished_run_id is not None:
            raise ValueError("Ticket has an unfinished StepRun; recovery required")

        # 4. Use database time after all checks. Only the first claim is
        # supported here, so attempt_no is 1, not an inferred retry count.
        now = session.scalar(select(func.clock_timestamp()))
        data = progress.model_dump(mode="json")
        data["jobs"][index]["status"] = "running"
        updated = StateData.model_validate(data)
        updated_data = updated.model_dump(mode="json")
        version = state.version + 1

        claim = self._stage_attempt(
            job_id=job_id, job_attempt_id=job_attempt_id, attempt_no=1,
            lease_token=lease_token, worker_id=worker_id, now=now, duration=duration,
            state_version=version, progress=updated,
        )
        state.data = updated_data
        state.version = version
        session.flush()
        return claim

    @staticmethod
    def validate_claim_request(
        *, ticket_id: UUID, job_attempt_id: UUID, lease_token: UUID,
        worker_id: str, expected_state_version: int, lease_duration_seconds: int,
    ) -> timedelta:
        """Shared request validation for first claims and recovery claims."""
        for field, value in (
            ("ticket_id", ticket_id), ("job_attempt_id", job_attempt_id),
            ("lease_token", lease_token),
        ):
            if not isinstance(value, UUID):
                raise TypeError(f"{field} must be a UUID")
        if not isinstance(worker_id, str) or not worker_id.strip() or len(worker_id) > 150:
            raise ValueError("worker_id must contain 1 to 150 characters")
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("expected_state_version must be a positive integer")
        if type(lease_duration_seconds) is not int or lease_duration_seconds < 1:
            raise ValueError("lease_duration_seconds must be a positive integer")
        return timedelta(seconds=lease_duration_seconds)

    def _stage_attempt(
        self, *, job_id: UUID, job_attempt_id: UUID, attempt_no: int,
        lease_token: UUID, worker_id: str, now: datetime, duration: timedelta,
        state_version: int, progress: StateData,
        purpose: ExecutionPurpose = "execution",
    ) -> ClaimedJobAttempt:
        """Construct and add ownership after the operation-specific checks."""
        expires_at = now + duration
        self._session.add(JobAttempt(
            id=job_attempt_id, job_id=job_id, attempt_no=attempt_no,
            purpose=purpose, status="running", started_at=now, ended_at=None,
            worker_id=worker_id, lease_token=lease_token,
            lease_expires_at=expires_at, error_json=None,
        ))
        return ClaimedJobAttempt(
            job_attempt_id=job_attempt_id, job_id=job_id, attempt_no=attempt_no,
            lease_token=lease_token, lease_expires_at=expires_at,
            state_version=state_version, state_data=progress, purpose=purpose,
        )

    def stage_reclaimed_attempt(
        self, *, source: JobAttempt, progress: StateData, state_version: int,
        job_attempt_id: UUID, lease_token: UUID, worker_id: str,
        duration: timedelta, not_before: datetime,
    ) -> ClaimedJobAttempt:
        """Insert a normal execution attempt for an already validated Job reclaim.

        Internal write boundary, NOT a standalone recovery or claim API. The
        coordinator must hold the Ticket, State and history locks, verify the
        current block and pending action, latest source attempt, routing,
        absence of unfinished work, fresh IDs/token, due time and budget. All
        arguments must be from that locked inspection or a validated claim
        request. The coordinator MUST authorise the action and clear the exact
        block before committing the same transaction. On any error roll back
        the entire transition. Do not start work or change State here.
        """
        return self._stage_recovery_attempt(
            source=source, progress=progress, state_version=state_version,
            job_attempt_id=job_attempt_id, lease_token=lease_token, worker_id=worker_id,
            duration=duration, not_before=not_before, source_step_run_id=None,
        )

    def stage_retry_attempt(
        self, *, source: JobAttempt, progress: StateData, state_version: int,
        job_attempt_id: UUID, lease_token: UUID, worker_id: str,
        duration: timedelta, not_before: datetime, source_step_run_id: UUID,
    ) -> ClaimedJobAttempt:
        """Stage new ownership for a validated interrupted-Step retry.

        The coordinator MUST retain the Ticket/State/history locks, verify
        the pending action, block, policy, capability and complete lineage,
        then create the replacement StepRun and select it in State before
        authorising the action and clearing the block in the same transaction.
        The intermediate claim still describes the old State; never execute
        or commit it on its own. No handler is called here.
        """
        if not isinstance(source_step_run_id, UUID):
            raise TypeError("source_step_run_id must be a UUID")
        return self._stage_recovery_attempt(
            source=source, progress=progress, state_version=state_version,
            job_attempt_id=job_attempt_id, lease_token=lease_token, worker_id=worker_id,
            duration=duration, not_before=not_before, source_step_run_id=source_step_run_id,
        )

    def stage_reconciliation_attempt(
        self, *, source: JobAttempt, progress: StateData, state_version: int,
        job_attempt_id: UUID, lease_token: UUID, worker_id: str,
        duration: timedelta, not_before: datetime, source_step_run_id: UUID,
    ) -> ClaimedJobAttempt:
        """Stage ownership for the first probe of an interrupted normal Step.

        Internal write boundary. The coordinator holds Ticket/State/history
        locks and has validated the pending reconciliation action, block,
        pinned policy, capability, lineage and budget. It MUST insert the
        separate probe StepRun and authorise the action in this transaction.
        Preserve the block and logical State. This lease is for reconciliation
        only; neither handler may run before commit and ownership verification.
        Repeated probe recovery requires a separate validated transition.
        """
        if not isinstance(source_step_run_id, UUID):
            raise TypeError("source_step_run_id must be a UUID")
        return self._stage_recovery_attempt(
            source=source, progress=progress, state_version=state_version,
            job_attempt_id=job_attempt_id, lease_token=lease_token, worker_id=worker_id,
            duration=duration, not_before=not_before, source_step_run_id=source_step_run_id,
            purpose="reconciliation",
        )

    def _stage_recovery_attempt(
        self, *, source: JobAttempt, progress: StateData, state_version: int,
        job_attempt_id: UUID, lease_token: UUID, worker_id: str,
        duration: timedelta, not_before: datetime, source_step_run_id: UUID | None,
        purpose: ExecutionPurpose = "execution",
    ) -> ClaimedJobAttempt:
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")
        label = ("Reconciliation" if purpose == "reconciliation" else
                 "Job reclaim" if source_step_run_id is None else "Step retry")
        if (source.status != "failed" or source.purpose != "execution"
                or source.ended_at is None or source.lease_expires_at is None
                or not source.started_at <= source.lease_expires_at <= source.ended_at
                or type(source.attempt_no) is not int
                or not 1 <= source.attempt_no < 2_147_483_647):
            raise ValueError(f"Invalid source JobAttempt for {label}")
        if not isinstance(duration, timedelta) or duration <= timedelta(0):
            raise ValueError(f"{label} requires a positive lease duration")
        if job_attempt_id == source.id or lease_token == source.lease_token:
            raise ValueError(f"{label} requires a fresh attempt ID and lease token")
        job = next((item for item in progress.jobs if item.id == source.job_id), None)
        allowed = {"completed", "skipped", "idle"}
        if source_step_run_id is not None:
            allowed.add("running")
        valid_job = (progress.ticket.status == "in_progress" and job is not None
                     and job.status == "running"
                     and all(step.status in allowed for step in job.steps))
        if source_step_run_id is None:
            if not valid_job or not any(step.status == "idle" for step in job.steps):
                raise ValueError("Job reclaim requires an in-progress Ticket at a Step boundary")
        else:
            if not valid_job or [step.step_run_id for step in job.steps if step.status == "running"] != [source_step_run_id]:
                raise ValueError(f"{label} requires the selected interrupted Step on a running Job")
        # Allocate a full lease as late as possible, after all coordinator checks.
        now = session.scalar(select(func.clock_timestamp()))
        if now < not_before or now < source.ended_at:
            raise ValueError(f"{label} is not due")
        claim = self._stage_attempt(
            job_id=source.job_id, job_attempt_id=job_attempt_id,
            attempt_no=source.attempt_no + 1, lease_token=lease_token,
            worker_id=worker_id, now=now, duration=duration,
            state_version=state_version, progress=progress, purpose=purpose,
        )
        session.flush()
        return claim

    def renew_lease(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        lease_duration_seconds: int,
    ) -> datetime:
        """Extend an owned, unexpired normal execution lease; never commit.

        Use a dedicated short transaction, without pending business writes.
        The caller must commit before relying on the returned expiry. A
        blocked Ticket, ended Attempt, wrong token or expired lease cannot
        be renewed. Reconciliation requires its own purpose-checked path.

        Lock Ticket before JobAttempt (State is not read or changed). Use
        the database clock after acquiring the locks, not the Worker clock.
        Renewal neither rotates the token nor authorises a business effect.
        The expiry is at least now + duration, without accumulating time
        across early renewals or shortening an existing longer lease.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")

        for field, value in (
            ("ticket_id", ticket_id), ("job_id", job_id),
            ("job_attempt_id", job_attempt_id), ("lease_token", lease_token),
        ):
            if not isinstance(value, UUID):
                raise TypeError(f"{field} must be a UUID")
        if type(lease_duration_seconds) is not int or lease_duration_seconds < 1:
            raise ValueError("lease_duration_seconds must be a positive integer")
        duration = timedelta(seconds=lease_duration_seconds)

        # 1. The Ticket row serialises renewal, blocking and recovery.
        has_block = session.scalar(
            select(Ticket.execution_block.is_not(None))
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )
        if has_block is None:
            raise LookupError("Ticket not found")
        if has_block:
            raise ValueError("Ticket execution is blocked")

        # 2. Scope the locked Attempt to its actual persisted Job and Ticket.
        # Do not lock an unrelated Attempt while holding this Ticket's lock.
        # Job ownership is immutable after initialisation. Refresh a cached
        # ORM instance so old status, token, purpose or expiry cannot win.
        attempt = session.scalar(
            select(JobAttempt)
            .join(Job, Job.id == JobAttempt.job_id)
            .where(
                JobAttempt.id == job_attempt_id,
                JobAttempt.job_id == job_id,
                Job.ticket_id == ticket_id,
            )
            .with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        )
        if attempt is None:
            raise LookupError("JobAttempt not found for Ticket and Job")
        self.validate_lease_owner(attempt, lease_token=lease_token, purpose="execution")

        # Recheck expiry with database time after the locks, including equality.
        now = session.scalar(select(func.clock_timestamp()))
        return self._extend_locked_lease(attempt, now=now, duration=duration)

    @staticmethod
    def validate_lease_owner(
        attempt: JobAttempt, *, lease_token: UUID, purpose: ExecutionPurpose,
    ) -> None:
        """Validate ownership of an already locked and scoped attempt."""
        if attempt.status != "running" or attempt.ended_at is not None:
            raise ValueError("JobAttempt is not running")
        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")
        if attempt.purpose != purpose:
            raise ValueError(f"JobAttempt purpose is not {purpose}")

    @staticmethod
    def require_live_lease(attempt: JobAttempt, now: datetime) -> datetime:
        """Return the persisted expiry only if it is strictly after DB time."""
        if attempt.lease_expires_at is None or attempt.lease_expires_at <= now:
            raise ValueError("Execution lease has expired")
        return attempt.lease_expires_at

    def _extend_locked_lease(
        self, attempt: JobAttempt, *, now: datetime, duration: timedelta,
    ) -> datetime:
        """Shared non-shortening lease update after purpose-specific checks."""
        current = self.require_live_lease(attempt, now)
        expires_at = now + duration
        if expires_at <= current:
            return current
        attempt.lease_expires_at = expires_at
        self._session.flush()
        return expires_at

    def stage_reconciliation_lease_renewal(
        self, *, attempt: JobAttempt, lease_token: UUID,
        inspected_at: datetime, duration: timedelta,
    ) -> datetime:
        """Extend a probe lease after the coordinator's full locked inspection.

        Internal write boundary only. The caller must retain the Ticket,
        State, execution history locks and validated authorised action and
        block, recheck policy/capability, and use the exact inspected row
        and DB timestamp. This does not establish reconciliation authority
        on its own. Re-sample DB time at the write boundary; never revive an
        expired lease. No State, block, action or source record is changed.
        The caller owns commit and must roll back on any error.
        """
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(lease_token, UUID):
            raise TypeError("lease_token must be a UUID")
        if not isinstance(duration, timedelta) or duration <= timedelta(0):
            raise ValueError("Reconciliation requires a positive lease duration")
        self.validate_lease_owner(attempt, lease_token=lease_token, purpose="reconciliation")
        if attempt.error_json is not None:
            raise ValueError("Running reconciliation JobAttempt has error diagnostics")
        now = self._session.scalar(select(func.clock_timestamp()))
        if now < inspected_at or now < attempt.started_at:
            raise ValueError("Database clock precedes reconciliation inspection")
        return self._extend_locked_lease(attempt, now=now, duration=duration)

    def finalise_attempt(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        expected_state_version: int,
        error: ErrorData | None = None,
    ) -> FinalisedJobAttempt:
        """Close an owned normal Attempt after its Job reaches a stopping point.

        Derive execution status from persistent logical Job progress:
        completed -> completed, waiting -> yielded, failed -> failed.
        A definitive failure requires ErrorData; other endings forbid it.
        All current Attempt StepRuns must be ended and consistent with State.
        This is not a recovery operation and cannot close expired ownership,
        bypass a block or resolve an uncertain external effect.

        Lock Ticket, State, scoped Attempt, then its StepRuns. Use database
        time after locking. Do not modify State, release/rotate the token,
        alter StepRun history, or commit. The caller must roll back on error
        and commit before treating the attempt as ended. If interrupted after
        StepRun finalisation, recovery must resolve the remaining Attempt.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")

        for field, value in (
            ("ticket_id", ticket_id), ("job_id", job_id),
            ("job_attempt_id", job_attempt_id), ("lease_token", lease_token),
        ):
            if not isinstance(value, UUID):
                raise TypeError(f"{field} must be a UUID")
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("expected_state_version must be a positive integer")

        # Revalidate before persistence; do not retain the caller's mutable
        # diagnostic object. A model_copy(update=...) can bypass validation.
        error_json = None
        if error is not None:
            if not isinstance(error, ErrorData):
                raise TypeError("error must be ErrorData")
            error_json = ErrorData.model_validate(
                error.model_dump(mode="python")
            ).model_dump(mode="json")

        # 1. Ticket first: only SQL NULL means there is no block.
        has_block = session.scalar(
            select(Ticket.execution_block.is_not(None))
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )
        if has_block is None:
            raise LookupError("Ticket not found")
        if has_block:
            raise ValueError("Ticket execution is blocked")

        # 2. Refresh and validate the persistent State snapshot.
        state = session.scalar(
            select(State).where(State.ticket_id == ticket_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if state is None:
            raise LookupError("State not found")
        if state.version != expected_state_version:
            raise ValueError("State version mismatch")
        progress = StateData.model_validate(state.data)
        if progress.ticket.id != ticket_id:
            raise ValueError("State Ticket mismatch")
        if progress.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")

        index = next((i for i, item in enumerate(progress.jobs) if item.id == job_id), None)
        if index is None:
            raise ValueError("Job does not exist in State")
        job = progress.jobs[index]
        if any(item.status != "completed" for item in progress.jobs[:index]):
            raise ValueError("Previous Jobs are not completed")
        if any(item.outcome == "declined" for item in progress.jobs[:index]):
            raise ValueError("Previous Job has declined outcome")
        if job.status not in ("completed", "waiting", "failed"):
            raise ValueError("Job has not reached a normal finalisation point")

        final_status: ExecutionStatus = {
            "completed": "completed", "waiting": "yielded", "failed": "failed",
        }[job.status]
        if final_status == "failed" and error_json is None:
            raise ValueError("Failed attempts require ErrorData")
        if final_status != "failed" and error_json is not None:
            raise ValueError("ErrorData is only allowed for failed attempts")

        # Logical progress must agree with the stopping point. A decline can
        # leave an untouched suffix; ordinary completion uses skipped Steps.
        if any(step.status == "running" for step in job.steps):
            raise ValueError("Job has a running Step")
        if job.status == "completed":
            allowed = {"completed", "skipped"}
            if job.outcome == "declined":
                allowed.add("idle")
            if any(step.status not in allowed for step in job.steps):
                raise ValueError("Completed Job has inconsistent Step progress")
        elif (
            sum(step.status == job.status for step in job.steps) != 1
            or any(step.status not in ("completed", "skipped", "idle", job.status)
                   for step in job.steps)
        ):
            raise ValueError("Job stopping point does not match Step progress")

        # 3. Lock only the Attempt belonging to this Ticket, Job and pinned
        # Workflow; refresh the identity map. Job ownership is immutable.
        attempt = session.scalar(
            select(JobAttempt)
            .join(Job, Job.id == JobAttempt.job_id)
            .where(
                JobAttempt.id == job_attempt_id,
                JobAttempt.job_id == job_id,
                Job.ticket_id == ticket_id,
                Job.workflow_id == job.workflow_id,
            )
            .with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        )
        if attempt is None:
            raise LookupError("JobAttempt not found for Ticket, Job and Workflow")
        if attempt.status != "running" or attempt.ended_at is not None:
            raise ValueError("JobAttempt is not running")
        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")
        if attempt.purpose != "execution":
            raise ValueError("JobAttempt purpose is not execution")

        # 4. Fresh SQL projections under StepRun locks. Verify the current
        # Attempt's own history; previously completed Steps may belong to
        # older Attempts after resumption. Never edit existing StepRuns.
        runs = session.execute(
            select(StepRun.id, StepRun.step_key, StepRun.status,
                   StepRun.outcome, StepRun.ended_at)
            .where(StepRun.job_attempt_id == job_attempt_id)
            .order_by(StepRun.id).with_for_update(of=StepRun)
        ).all()
        if any(status == "running" or ended_at is None
               for _, _, status, _, ended_at in runs):
            raise ValueError("JobAttempt has an unfinished StepRun")
        if not runs:
            raise ValueError("JobAttempt has no StepRun history")

        selected = {step.step_run_id: step for step in job.steps if step.step_run_id is not None}
        if len(selected) != sum(step.step_run_id is not None for step in job.steps):
            raise ValueError("Duplicate StepRun reference in Job progress")
        expected_status = {"completed": "completed", "waiting": "yielded", "failed": "failed"}
        for run_id, key, status, outcome, _ in runs:
            step = selected.get(run_id)
            if (step is None or step.key != key or expected_status.get(step.status) != status
                    or step.outcome != outcome):
                raise ValueError("JobAttempt StepRun history does not match State")

        # Require the stopping result to be produced by this Attempt, not
        # merely selected from an earlier one. Completed Steps in the prior
        # prefix may be from previous Attempts, but the last executed Step
        # must be part of this Attempt's normal finalisation.
        last_executed = next((step for step in reversed(job.steps) if step.step_run_id is not None), None)
        run_ids = {row[0] for row in runs}
        if (last_executed is None or last_executed.status != job.status
                or last_executed.step_run_id not in run_ids):
            raise ValueError("Job stopping result is not from this JobAttempt")
        if attempt.attempt_no == 1 and set(selected) != run_ids:
            # A first attempt has no earlier attempt from which a completed
            # prefix could legitimately originate.
            raise ValueError("First JobAttempt history does not cover State")

        # 5. Recheck expiry after acquiring all locks. Never revive or close
        # expired ownership through the normal path. Preserve the lease
        # metadata for history; the terminal status releases ownership.
        now = session.scalar(select(func.clock_timestamp()))
        if attempt.lease_expires_at is None or attempt.lease_expires_at <= now:
            raise ValueError("Execution lease has expired")
        if now < attempt.started_at or any(row[4] > now for row in runs):
            raise ValueError("JobAttempt end time precedes execution history")

        attempt.status = final_status
        attempt.ended_at = now
        attempt.error_json = error_json
        session.flush()
        return FinalisedJobAttempt(
            job_attempt_id=job_attempt_id, job_id=job_id,
            status=final_status, ended_at=now,
        )
