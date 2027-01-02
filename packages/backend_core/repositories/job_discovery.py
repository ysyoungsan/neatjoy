"""Read-only, paged discovery for Ticket lifecycle work and normal Job claims."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.reconciliation import RECONCILIATION_STEP, RECONCILIATION_TYPE, ReconciliationRequest
from backend_core.schemas.state import StateData
from backend_core.schemas.statuses import TicketClosureReason
from backend_core.schemas.workflow import StepDefinition, StepType, WorkflowDefinition

from .claim import ClaimRepository, ClaimRules, PendingWait, VerifyReconciliation
from .job_context import JobContextRepository
from .ticket import TicketRepository


class JobCandidate(TypedDict):
    """Optimistic arguments for JobFlowManager.run_job. No ownership is granted."""

    ticket_id: UUID
    job_id: UUID
    expected_state_version: int
    expected_previous_attempt_id: UUID | None
    wait_response_id: UUID | None


@dataclass(frozen=True)
class JobDiscoveryPage:
    candidates: tuple[JobCandidate, ...]
    next_after_ticket_id: UUID | None


@dataclass(frozen=True)
class TicketCandidate:
    ticket_id: UUID
    action: Literal["initialise", "execute", "finalise"]
    expected_state_version: int | None = None
    job: JobCandidate | None = None
    closure_reason: TicketClosureReason | None = None
    wait_type: StepType | None = None


@dataclass(frozen=True)
class TicketDiscoveryPage:
    candidates: tuple[TicketCandidate, ...]
    next_after_ticket_id: UUID | None


@dataclass
class _TicketEvidence:
    """Batch-loaded records for one Ticket. Only claim arguments leave the transaction."""

    version: int
    progress: StateData
    index: int | None
    prior: dict | None
    plan: dict[UUID, UUID] = field(default_factory=dict)
    definitions: dict[UUID, dict] = field(default_factory=dict)
    attempts: list[JobAttempt] = field(default_factory=list)
    runs: list[StepRun] = field(default_factory=list)
    outputs: list[JobOutput] = field(default_factory=list)


class JobDiscoveryRepository:
    """Read one page in the caller's transaction without reserving any work."""

    def __init__(
        self, session: Session, *,
        supports_step: Callable[[StepDefinition], bool] | None = None,
        supports_retry: Callable[[str], bool] | None = None,
        supports_investigation: Callable[[str], bool] | None = None,
        verify_reconciliation: VerifyReconciliation | None = None,
    ):
        self._session = session
        self._claims = ClaimRepository(session)
        self._supports_step = supports_step
        self._supports_retry = supports_retry
        self._supports_investigation = supports_investigation
        self._verify_reconciliation = verify_reconciliation

    def discover_jobs(self, *, limit: int, after_ticket_id: UUID | None = None) -> JobDiscoveryPage:
        """Return only executable Jobs, preserving the Job-only polling interface."""
        page = self._discover(limit, after_ticket_id, lifecycle=False)
        return JobDiscoveryPage(
            tuple(item.job for item in page.candidates if item.job is not None), page.next_after_ticket_id,
        )

    def discover_tickets(self, *, limit: int, after_ticket_id: UUID | None = None) -> TicketDiscoveryPage:
        """Include initialisation and pending closure even when no Job can be claimed."""
        return self._discover(limit, after_ticket_id, lifecycle=True)

    def discover_ticket(self, ticket_id: UUID) -> TicketCandidate | None:
        """Re-evaluate one Ticket after a release or restart, without scanning its neighbours."""
        if not isinstance(ticket_id, UUID):
            raise TypeError("ticket_id must be a UUID")
        page = self._discover(1, None, lifecycle=True, ticket_id=ticket_id)
        return page.candidates[0] if page.candidates else None

    def _discover(
        self, limit: int, after_ticket_id: UUID | None, *, lifecycle: bool, ticket_id: UUID | None = None,
    ) -> TicketDiscoveryPage:
        """Limit Tickets inspected, including those with no actionable response.

        Advance the cursor even on an empty page. Start each new sweep at None.
        """
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if after_ticket_id is not None and not isinstance(after_ticket_id, UUID):
            raise TypeError("after_ticket_id must be a UUID")
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")

        snapshots, candidates, cursor = self._read_snapshots(limit, after_ticket_id, lifecycle, ticket_id)
        if not snapshots:
            return TicketDiscoveryPage(tuple(candidates.values()), cursor)
        self._load_evidence(snapshots)
        now = session.scalar(select(func.clock_timestamp()))
        waits: dict[UUID, PendingWait] = {}
        context_jobs = {}
        for ticket, evidence in snapshots.items():
            progress, index = evidence.progress, evidence.index
            if evidence.plan != {j.id: j.workflow_id for j in progress.jobs}:
                continue
            if any(run.ended_at is None for run in evidence.runs):
                continue
            try:
                workflows = {key: WorkflowDefinition.model_validate(data)
                             for key, data in evidence.definitions.items()}
                entries = {
                    j.id: ClaimRules.entry_step(workflows[j.workflow_id], j, closing=index is None) for j in progress.jobs
                }
                job = progress.jobs[index] if index is not None else None
                # A claim can run multiple Steps before it yields. Leave the
                # Job for a capable Worker if any remaining handler is missing.
                if job is not None and progress.ticket.type == RECONCILIATION_TYPE:
                    if (len(job.steps) != 1 or entries[job.id] is None
                            or entries[job.id].handler != RECONCILIATION_STEP or not self._can_investigate(ticket)):
                        continue
                elif job is not None and self._supports_step is not None and any(
                    not self._supports_step(definition)
                    for definition, saved in zip(workflows[job.workflow_id].steps, job.steps)
                    if saved.status in ("idle", "waiting")
                ):
                    continue
                previous = ClaimRules.check_attempts(progress, job, evidence.attempts)
                reserved = self._claims.check_history(
                    progress, workflows, evidence.attempts, evidence.runs, evidence.outputs,
                    entries, now, self._supports_retry, self._verify_reconciliation,
                )
                if job is None:
                    candidates[ticket] = TicketCandidate(
                        ticket, "finalise", evidence.version, closure_reason=TicketRepository.automatic_closure(progress),
                    )
                    continue
                step = entries[job.id]
                if step is None:
                    continue
                wait_id = ClaimRules.selected_wait(
                    progress, index, step, previous, evidence.runs, reserved, evidence.prior,
                )
            except ValueError:
                # Unresolved, inconsistent or not yet ready. Database failures propagate.
                continue
            if wait_id is not None:
                waits[ticket] = PendingWait(step, wait_id, evidence.outputs)
            context_jobs[ticket] = (job, workflows[job.workflow_id])
            candidate = JobCandidate(
                ticket_id=ticket, job_id=job.id, expected_state_version=evidence.version,
                expected_previous_attempt_id=previous.id if previous else None, wait_response_id=None,
            )
            candidates[ticket] = TicketCandidate(
                ticket, "execute", evidence.version, job=candidate, wait_type=step.type if wait_id else None,
            )

        eligible = JobContextRepository(session).select_contexts(context_jobs.values())
        for ticket, (job, _) in context_jobs.items():
            if job.id not in eligible:
                del candidates[ticket]
                waits.pop(ticket, None)

        responses = self._claims.wait_responses(waits)
        for ticket in waits:
            if ticket in responses:
                candidate = candidates[ticket].job
                assert candidate is not None
                candidate["wait_response_id"] = responses[ticket]
            else:
                del candidates[ticket]
        return TicketDiscoveryPage(tuple(candidates[key] for key in sorted(candidates)), cursor)

    def _can_investigate(self, ticket_id: UUID) -> bool:
        """Leave T2 for a Worker with a probe and verifier for the original pinned Step."""
        if self._supports_investigation is None:
            return False
        request = ReconciliationRequest.model_validate(self._session.scalar(
            select(Ticket.request_json).where(Ticket.id == ticket_id)
        ))
        row = self._session.execute(
            select(Workflow.definition, StepRun.step_key)
            .select_from(Job).join(Workflow, Workflow.id == Job.workflow_id)
            .join(JobAttempt, JobAttempt.job_id == Job.id).join(StepRun, StepRun.job_attempt_id == JobAttempt.id)
            .where(Job.ticket_id == request.source_ticket_id, Job.id == request.source_job_id,
                   JobAttempt.id == request.source_job_attempt_id, StepRun.id == request.source_step_run_id)
        ).one_or_none()
        if row is None:
            return False
        workflow = WorkflowDefinition.model_validate(row.definition)
        return any(step.key == row.step_key and self._supports_investigation(step.handler) for step in workflow.steps)

    def _read_snapshots(
        self, limit: int, after_ticket_id: UUID | None, lifecycle: bool, ticket_id: UUID | None,
    ) -> tuple[dict[UUID, _TicketEvidence], dict[UUID, TicketCandidate], UUID | None]:
        session = self._session
        latest = (
            select(State.id).where(State.ticket_id == Ticket.id)
            .order_by(State.version.desc()).limit(1).correlate(Ticket).scalar_subquery()
        )
        occupied = (
            select(Job.id).join(JobAttempt, JobAttempt.job_id == Job.id)
            .where(Job.ticket_id == Ticket.id, JobAttempt.ended_at.is_(None)).exists()
        )
        eligible = State.data["ticket"]["status"].as_string().in_(("open", "in_progress"))
        if lifecycle:
            has_jobs = select(Job.id).where(Job.ticket_id == Ticket.id).exists()
            eligible = or_(eligible, State.id.is_(None) & ~has_jobs)
        # The prior snapshot is evidence only for an interrupted wait reservation.
        before = aliased(State)
        query = (
            select(
                Ticket.id.label("ticket_id"),
                State.version,
                State.data,
                before.data.label("previous_data"),
            )
            .select_from(Ticket).join(State, State.id == latest, isouter=lifecycle)
            .outerjoin(before, (before.ticket_id == Ticket.id) & (before.version == State.version - 1))
            .where(Ticket.execution_block.is_(None), ~occupied, eligible)
            .order_by(Ticket.id).limit(limit + 1)
        )
        if ticket_id is not None:
            query = query.where(Ticket.id == ticket_id)
        if after_ticket_id is not None:
            query = query.where(Ticket.id > after_ticket_id)
        rows = session.execute(query).all()
        cursor = rows[limit - 1].ticket_id if len(rows) > limit else None
        snapshots = {}
        candidates = {}
        for row in rows[:limit]:
            ticket_id = row.ticket_id
            if row.version is None:
                candidates[ticket_id] = TicketCandidate(ticket_id, "initialise")
                continue
            try:
                progress = StateData.model_validate(row.data)
                if progress.ticket.id != ticket_id:
                    continue
                if lifecycle and TicketRepository.automatic_closure(progress):
                    snapshots[ticket_id] = _TicketEvidence(row.version, progress, None, row.previous_data)
                    continue
                index = next((i for i, job in enumerate(progress.jobs) if job.status != "completed"), None)
                if index is None or progress.jobs[index].status not in ("idle", "waiting", "running"):
                    continue
                ClaimRules.check_job_order(progress, index, row.version)
                snapshots[ticket_id] = _TicketEvidence(row.version, progress, index, row.previous_data)
            except ValueError:
                # Bad progress belongs to recovery. Do not stall unrelated Tickets.
                continue
        return snapshots, candidates, cursor

    def _load_evidence(self, snapshots: dict[UUID, _TicketEvidence]) -> None:
        session = self._session
        # Batch each kind of evidence across the page. Scope by the persisted Job
        # plan so references in another Ticket's JSON cannot supply evidence.
        for row in session.execute(
            select(Job.ticket_id, Job.id.label("job_id"), Job.workflow_id, Workflow.definition)
            .join(Workflow, Workflow.id == Job.workflow_id).where(Job.ticket_id.in_(snapshots))
        ):
            snapshots[row.ticket_id].plan[row.job_id] = row.workflow_id
            snapshots[row.ticket_id].definitions[row.workflow_id] = row.definition

        owners = {}
        for row in session.execute(
            select(Job.ticket_id, JobAttempt).join(JobAttempt, JobAttempt.job_id == Job.id)
            .where(Job.ticket_id.in_(snapshots)).execution_options(populate_existing=True)
        ):
            snapshots[row.ticket_id].attempts.append(row.JobAttempt)
            owners[row.JobAttempt.id] = row.ticket_id

        if owners:
            for run in session.scalars(
                select(StepRun).where(StepRun.job_attempt_id.in_(owners)).execution_options(populate_existing=True)
            ):
                snapshots[owners[run.job_attempt_id]].runs.append(run)

        ids = {value for item in snapshots.values() for value in item.progress.outputs.values()}
        if ids:
            for row in session.execute(
                select(Job.ticket_id, JobOutput).join(JobOutput, JobOutput.job_id == Job.id)
                .where(Job.ticket_id.in_(snapshots), JobOutput.id.in_(ids)).execution_options(populate_existing=True)
            ):
                snapshot = snapshots[row.ticket_id]
                output = row.JobOutput
                if snapshot.progress.outputs.get(output.key) == output.id:
                    snapshot.outputs.append(output)
