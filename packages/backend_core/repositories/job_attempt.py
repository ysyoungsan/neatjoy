"""Caller-transaction-owned normal JobAttempt lifecycle operations."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.state import JobProgress, StateData
from backend_core.schemas.statuses import ExecutionStatus
from backend_core.schemas.workflow import WorkflowDefinition

from .claim import VerifyReconciliation, check_history, check_wait_response, entry_step
from .state import StateRepository


@dataclass(frozen=True)
class ClaimedJobAttempt:
    job_attempt_id: UUID
    job_id: UUID
    attempt_no: int
    lease_token: UUID
    lease_expires_at: datetime
    state_version: int
    state_data: StateData
    wait_response_id: UUID | None = None


@dataclass(frozen=True)
class FinalisedJobAttempt:
    job_attempt_id: UUID
    job_id: UUID
    status: ExecutionStatus
    ended_at: datetime


class JobAttemptRepository:
    """Manage durable JobAttempt ownership.

    Supports first execution and resumption on an in-progress Ticket,
    normal lease renewal, and normal finalisation after StepRunRepository
    has persisted logical Job progress. Renewal and finalisation do not
    advance State.

    All cooperating writers must acquire the Ticket row lock first. The
    caller owns the transaction and must commit before invoking any handler.
    The returned snapshot alone is not authority after commit ambiguity or
    lease loss. Resolve ambiguous commits using the preallocated attempt ID
    and token before taking further action (future recovery service).
    """

    def __init__(
        self, session: Session, *,
        supports_retry: Callable[[str], bool] | None = None,
        verify_reconciliation: VerifyReconciliation | None = None,
    ):
        self._session = session
        self._supports_retry = supports_retry
        self._verify_reconciliation = verify_reconciliation
        self._states = StateRepository(session)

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
        expected_previous_attempt_id: UUID | None = None,
        wait_response_id: UUID | None = None,
    ) -> ClaimedJobAttempt:
        """Claim a first execution or resume the exact observed Attempt.

        A business wait also requires the matching persisted response ID.
        A claim after repair keeps the current State version. The expected
        Attempt guards against a stale claim at that same version.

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
        for field, value in (("expected_previous_attempt_id", expected_previous_attempt_id),
                             ("wait_response_id", wait_response_id)):
            if value is not None and not isinstance(value, UUID):
                raise TypeError(f"{field} must be a UUID")
        duration = self.validate_claim_request(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id, lease_token=lease_token,
            worker_id=worker_id, expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds,
        )

        # 1. Ticket first. A SQL predicate distinguishes absent row, SQL NULL
        # and any non-null block without depending on JSON or State parsing.
        self._lock_unblocked_ticket(ticket_id)

        # 2. State and the caller's optimistic snapshot.
        state = self._states.require_current(ticket_id, expected_state_version)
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
        if job.status != "idle" and expected_previous_attempt_id is None:
            raise ValueError("Job is not idle; resumption requires the previous JobAttempt ID")
        if job.status not in ("idle", "waiting", "running"):
            raise ValueError("Job is terminal")
        if job.status == "idle" and expected_previous_attempt_id is not None:
            raise ValueError("Idle Job cannot be resumed")
        if job.status == "waiting" and wait_response_id is None:
            raise ValueError("A waiting Job requires a response ID")
        if job.status == "idle" and any(step.status != "idle" for step in job.steps):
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
        workflow_ids = {item.workflow_id for item in progress.jobs}
        workflows = {
            key: WorkflowDefinition.model_validate(definition)
            for key, definition in session.execute(
                select(Workflow.id, Workflow.definition).where(Workflow.id.in_(workflow_ids))
            ).all()
        }
        if workflows.keys() != workflow_ids:
            raise LookupError("Workflow not found")
        entries = {item.id: entry_step(workflows[item.workflow_id], item) for item in progress.jobs}
        step = entries[job_id]
        if step is None:
            raise ValueError("Job has no eligible Step")

        # 3. Serialise ownership across all Jobs. An expired live row still
        # blocks a claim, even if the last Step already saved its result.
        job_ids = [item.id for item in progress.jobs]
        attempts = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id.in_(job_ids))
            .order_by(JobAttempt.id).with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        ).all()
        if any(a.status == "running" or a.ended_at is None for a in attempts):
            raise ValueError("Ticket has an unfinished JobAttempt; recovery required")
        history = defaultdict(list)
        for attempt in attempts:
            if attempt.id == job_attempt_id or attempt.lease_token == lease_token:
                raise ValueError("A fresh JobAttempt ID and lease token are required")
            history[attempt.job_id].append(attempt)
        for item in progress.jobs:
            prior = history[item.id]
            if item.status == "idle" and prior:
                raise ValueError("Idle Job has existing attempt history; recovery required")
            if item.status != "idle" and not prior:
                raise ValueError("Missing JobAttempt history")
            prior.sort(key=lambda a: a.attempt_no)
            if any(a.attempt_no != number for number, a in enumerate(prior, 1)):
                raise ValueError("Inconsistent JobAttempt numbering")
            if any(a.status == "completed" or a.ended_at > b.started_at for a, b in zip(prior, prior[1:])):
                raise ValueError("Inconsistent JobAttempt history")
            if item.status == "completed" and prior[-1].status not in ("completed", "failed"):
                raise ValueError("Previous Job has no completed result")

        previous = history[job_id][-1] if history[job_id] else None
        if previous is not None:
            if previous.id != expected_previous_attempt_id:
                raise ValueError("Previous JobAttempt mismatch")
            if job.status == "running" and (previous.status != "failed" or previous.recovery_json is None):
                raise ValueError("Missing recovery resolution")

        runs = session.scalars(
            select(StepRun).join(JobAttempt, StepRun.job_attempt_id == JobAttempt.id)
            .where(JobAttempt.job_id.in_(job_ids))
            .order_by(StepRun.id).with_for_update(of=StepRun)
            .execution_options(populate_existing=True)
        ).all()
        if any(run.status == "running" or run.ended_at is None for run in runs):
            raise ValueError("Ticket has an unfinished StepRun; recovery required")
        outputs = session.scalars(
            select(JobOutput).where(JobOutput.job_id.in_(job_ids), JobOutput.id.in_(progress.outputs.values()))
            .execution_options(populate_existing=True)
        ).all() if progress.outputs else []
        now = session.scalar(select(func.clock_timestamp()))
        reserved_run_id = check_history(
            session, progress, workflows, attempts, runs, outputs, entries, now,
            self._supports_retry, self._verify_reconciliation,
        )

        # 4. Reserve the response by advancing only the selected wait to
        # running/idle. Preserve the yielded run and original output IDs.
        wait_id = None
        if job.status == "waiting":
            wait_id = next(s.step_run_id for s in job.steps if s.key == step.key)
            if (previous.status not in ("yielded", "failed") or previous.recovery_json is not None
                    or not any(r.id == wait_id and r.job_attempt_id == previous.id for r in runs)):
                raise ValueError("Wait does not belong to the previous JobAttempt")
        elif reserved_run_id is not None:
            # Crash after accepting a response but before starting its Step.
            # Only the original reservation can be resumed at this version.
            before = self._states.at_version(ticket_id, state.version - 1)
            prior = StateData.model_validate(before.data) if before is not None else None
            if (prior is None or self._activate(prior, index, reserved_run_id) != progress):
                raise ValueError("Missing prior wait reservation")
            wait_id = reserved_run_id

        if wait_id is not None:
            if wait_response_id is None:
                raise ValueError("Missing reserved response ID")
            check_wait_response(session, ticket_id, step, wait_id, wait_response_id, outputs)
        elif wait_response_id is not None:
            raise ValueError("Unexpected wait response ID")

        if job.status != "running":
            progress = self._activate(progress, index, wait_id)
            state = self._states.stage_next(state, progress)

        # Resumption checks may have waited on business records. Grant the
        # full lease from fresh database time, after all checks have passed.
        if previous is not None:
            now = session.scalar(select(func.clock_timestamp()))
        attempt_no = previous.attempt_no + 1 if previous else 1
        expires_at = now + duration
        session.add(JobAttempt(
            id=job_attempt_id, job_id=job_id, attempt_no=attempt_no,
            status="running", started_at=now, ended_at=None,
            worker_id=worker_id, lease_token=lease_token,
            lease_expires_at=expires_at, error_json=None,
        ))
        session.flush()
        return ClaimedJobAttempt(
            job_attempt_id=job_attempt_id, job_id=job_id, attempt_no=attempt_no,
            lease_token=lease_token, lease_expires_at=expires_at,
            state_version=state.version, state_data=progress, wait_response_id=wait_response_id,
        )

    @staticmethod
    def _activate(progress: StateData, index: int, wait_id: UUID | None) -> StateData:
        data = progress.model_dump(mode="json")
        if index >= len(progress.jobs):
            raise ValueError("Missing prior wait reservation")
        job = data["jobs"][index]
        if wait_id is not None:
            selected = next((s for s in job["steps"] if s["step_run_id"] == str(wait_id)), None)
            if job["status"] != "waiting" or not selected or selected["status"] != "waiting":
                raise ValueError("Missing prior wait reservation")
            selected.update(status="idle", step_run_id=None, outcome=None)
        job["status"] = "running"
        return StateData.model_validate(data)

    @staticmethod
    def validate_claim_request(
        *, ticket_id: UUID, job_attempt_id: UUID, lease_token: UUID,
        worker_id: str, expected_state_version: int, lease_duration_seconds: int,
    ) -> timedelta:
        """Validate the claim arguments before acquiring execution locks."""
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

    def _lock_unblocked_ticket(self, ticket_id: UUID) -> None:
        has_block = self._session.scalar(
            select(Ticket.execution_block.is_not(None))
            .where(Ticket.id == ticket_id)
            .with_for_update()
        )
        if has_block is None:
            raise LookupError("Ticket not found")
        if has_block:
            raise ValueError("Ticket execution is blocked")

    def _lock_owned_attempt(
        self, ticket_id: UUID, job_id: UUID, job_attempt_id: UUID, lease_token: UUID,
    ) -> JobAttempt:
        # Scope the locked Attempt to its actual persisted Job and Ticket.
        # Do not lock an unrelated Attempt while holding this Ticket's lock.
        # Job ownership is immutable after initialisation. Refresh a cached
        # ORM instance so old status, token or expiry cannot win.
        attempt = self._session.scalar(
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
        self.validate_lease_owner(attempt, lease_token=lease_token)
        return attempt

    def load_execution(self, claim: ClaimedJobAttempt) -> tuple[WorkflowDefinition, JobProgress, int]:
        """Read the pinned Workflow and current progress for a committed live claim.

        A fresh JobFlow can attach between Steps of the same Attempt. Never
        fall back to the original claim snapshot or silently adopt a new owner.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")
        ticket_id = claim.state_data.ticket.id
        self._lock_unblocked_ticket(ticket_id)
        state = self._states.latest(ticket_id)
        if state is None:
            raise LookupError("State not found")
        if state.version < claim.state_version:
            raise ValueError("State precedes the claim")
        progress = StateData.model_validate(state.data)
        if progress.ticket.id != ticket_id or progress.ticket.status != "in_progress":
            raise ValueError("Invalid Ticket progress for execution")
        job = next((item for item in progress.jobs if item.id == claim.job_id), None)
        if job is None or job.status == "idle":
            raise ValueError("Claimed Job is missing or idle")

        attempt = self._lock_owned_attempt(ticket_id, claim.job_id, claim.job_attempt_id, claim.lease_token)
        if attempt.attempt_no != claim.attempt_no:
            raise ValueError("JobAttempt number mismatch")

        # A newer snapshot must never hide work already started on this
        # Attempt. Earlier Attempts were checked when the Job was claimed.
        selected = {s.key: (s.step_run_id, s.status, s.outcome) for s in job.steps}
        runs = session.execute(
            select(StepRun.step_key, StepRun.id, StepRun.status, StepRun.outcome)
            .where(StepRun.job_attempt_id == attempt.id)
        )
        for key, run_id, status, outcome in runs:
            logical_status = "waiting" if status == "yielded" else status
            if selected.get(key) != (run_id, logical_status, outcome):
                raise ValueError("State does not match this Attempt's StepRuns")

        definition = session.scalar(
            select(Workflow.definition)
            .join(Job, Job.workflow_id == Workflow.id)
            .where(Job.ticket_id == ticket_id, Job.id == job.id, Workflow.id == job.workflow_id)
        )
        if definition is None:
            raise LookupError("Pinned Workflow not found for Job")
        workflow = WorkflowDefinition.model_validate(definition)
        self.require_live_lease(attempt, session.scalar(select(func.clock_timestamp())))
        return workflow, job, state.version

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
        be renewed.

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
        self._lock_unblocked_ticket(ticket_id)

        attempt = self._lock_owned_attempt(ticket_id, job_id, job_attempt_id, lease_token)

        # Recheck expiry with database time after the locks, including equality.
        now = session.scalar(select(func.clock_timestamp()))
        return self._extend_locked_lease(attempt, now=now, duration=duration)

    @staticmethod
    def validate_lease_owner(
        attempt: JobAttempt, *, lease_token: UUID,
    ) -> None:
        """Validate ownership of an already locked and scoped attempt."""
        if attempt.status != "running" or attempt.ended_at is not None:
            raise ValueError("JobAttempt is not running")
        if attempt.lease_token != lease_token:
            raise ValueError("Invalid lease token")

    @staticmethod
    def require_live_lease(attempt: JobAttempt, now: datetime) -> datetime:
        """Return the persisted expiry only if it is strictly after DB time."""
        if attempt.lease_expires_at is None or attempt.lease_expires_at <= now:
            raise ValueError("Execution lease has expired")
        return attempt.lease_expires_at

    def _extend_locked_lease(
        self, attempt: JobAttempt, *, now: datetime, duration: timedelta,
    ) -> datetime:
        """Extend a live lease without shortening its current expiry."""
        current = self.require_live_lease(attempt, now)
        expires_at = now + duration
        if expires_at <= current:
            return current
        attempt.lease_expires_at = expires_at
        self._session.flush()
        return expires_at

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

        Lock the Ticket, scoped Attempt, then its StepRuns. Use database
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
        self._lock_unblocked_ticket(ticket_id)

        # 2. Refresh and validate the persistent State snapshot.
        state = self._states.require_current(ticket_id, expected_state_version)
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
        self.validate_lease_owner(attempt, lease_token=lease_token)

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
