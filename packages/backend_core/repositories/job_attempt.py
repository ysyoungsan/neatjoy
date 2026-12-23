"""Caller-transaction-owned first claims and normal execution lease renewal."""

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
from backend_core.schemas.state import StateData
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


class JobAttemptRepository:
    """Manage durable JobAttempt ownership.

    This stage supports the first execution claim of an untouched idle Job
    on an initialised, in-progress Ticket. Waiting resumption, interrupted
    claims, retries, reconciliation and release require separate operations;
    a normal claim must never repair or reset their history. Normal execution
    lease renewal changes ownership metadata without advancing State.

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

        for field, value in (
            ("ticket_id", ticket_id), ("job_id", job_id),
            ("job_attempt_id", job_attempt_id), ("lease_token", lease_token),
        ):
            if not isinstance(value, UUID):
                raise TypeError(f"{field} must be a UUID")
        if not isinstance(worker_id, str) or not worker_id.strip() or len(worker_id) > 150:
            raise ValueError("worker_id must contain 1 to 150 characters")
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("expected_state_version must be a positive integer")
        if type(lease_duration_seconds) is not int or lease_duration_seconds < 1:
            raise ValueError("lease_duration_seconds must be a positive integer")
        duration = timedelta(seconds=lease_duration_seconds)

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
        expires_at = now + duration
        data = progress.model_dump(mode="json")
        data["jobs"][index]["status"] = "running"
        updated = StateData.model_validate(data)
        updated_data = updated.model_dump(mode="json")
        version = state.version + 1

        attempt = JobAttempt(
            id=job_attempt_id, job_id=job_id, attempt_no=1,
            purpose="execution", status="running", started_at=now, ended_at=None,
            worker_id=worker_id, lease_token=lease_token,
            lease_expires_at=expires_at, error_json=None,
        )
        session.add(attempt)
        state.data = updated_data
        state.version = version
        session.flush()

        return ClaimedJobAttempt(
            job_attempt_id=job_attempt_id, job_id=job_id, attempt_no=1,
            lease_token=lease_token, lease_expires_at=expires_at,
            state_version=version, state_data=updated,
        )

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
        if attempt.status != "running" or attempt.ended_at is not None:
            raise ValueError("JobAttempt is not running")
        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")
        if attempt.purpose != "execution":
            raise ValueError("JobAttempt purpose is not execution")

        # 3. Recheck expiry with database time, including equality. A lease
        # that expired while waiting for either lock must not be revived.
        now = session.scalar(select(func.clock_timestamp()))
        if attempt.lease_expires_at is None or attempt.lease_expires_at <= now:
            raise ValueError("Execution lease has expired")

        # 4. A shorter request or an early heartbeat is a valid no-op, not
        # a reason to reduce the current lease or accumulate extra duration.
        expires_at = now + duration
        if expires_at <= attempt.lease_expires_at:
            return attempt.lease_expires_at

        attempt.lease_expires_at = expires_at
        session.flush()
        return expires_at
