"""Validate the two Tickets and publish a verified result in the caller's transaction."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import Job, JobAttempt, JobOutput, State, StepRun, Ticket, TicketType
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.reconciliation import (
    RECONCILIATION_OUTPUT, RECONCILIATION_STEP, RECONCILIATION_TYPE,
    InvestigationRecord, ReconciliationRequest, ReconciliationResult,
)
from backend_core.schemas.recovery_resolution import RecoveryResolution
from backend_core.schemas.state import StateData, StepProgress
from backend_core.schemas.workflow import StepDefinition

from .claim import ClaimRepository, ClaimRules
from .execution_block import ExecutionBlockRepository
from .job_attempt import JobAttemptRepository
from .job_output import JobOutputRepository
from .recovery import InterruptedStep, RecoveryRepository
from .state import StateRepository
from .step_run import StagedStepRun, StepRunRepository
from .ticket import TicketRepository


@dataclass(frozen=True)
class Investigation:
    """Only these values cross the transaction boundary for a read-only probe."""

    request: ReconciliationRequest
    original_request: dict
    block: ExecutionBlock
    source_version: int
    step: StepDefinition
    run_id: UUID
    started_at: datetime
    number: int

    @property
    def operation_key(self) -> str:
        return f"{self.request.source_job_id}:{self.step.key}"

    def matches(self, finding: ReconciliationResult, now: datetime) -> bool:
        return (
            finding.source_step_run_id == self.request.source_step_run_id
            and finding.reconciliation_step_run_id == self.run_id
            and all(item.operation_key == self.operation_key and self.started_at <= item.observed_at <= now
                    for item in finding.evidence)
        )


@dataclass(frozen=True)
class LockedInvestigation:
    investigation: Investigation
    state: State
    progress: StateData
    source: InterruptedStep

    def retry_permitted(self, supports_retry: Callable[[str], bool]) -> bool:
        source, investigation = self.source, self.investigation
        used = sum(run.status == "failed" and run.operation_key == investigation.operation_key
                   and run.id != investigation.request.source_step_run_id for run in source.runs)
        return ClaimRules.can_retry_step(source.step, used, supports_retry, reconciled=True)


class ReconciliationRepository:
    def __init__(self, session: Session):
        self._session = session
        self._claims = ClaimRepository(session)

    def lock(
        self, *, ticket_id: UUID, job_id: UUID, job_attempt_id: UUID,
        lease_token: UUID, step_run_id: UUID, expected_state_version: int,
    ) -> LockedInvestigation | None:
        """Recheck the live investigation and the exact interruption before and after I/O."""
        session = self._session
        request = ReconciliationRequest.model_validate(session.scalar(
            select(Ticket.request_json).where(Ticket.id == ticket_id)
        ))
        tickets = {row.id: row for row in session.scalars(
            select(Ticket).where(Ticket.id.in_([ticket_id, request.source_ticket_id]))
            .order_by(Ticket.id).with_for_update().execution_options(populate_existing=True)
        )}
        if (len(tickets) != 2 or tickets[ticket_id].request_json != request.model_dump(mode="json", exclude_none=True)
                or tickets[ticket_id].request_key != f"{RECONCILIATION_TYPE}:{request.execution_block_id}"):
            raise ValueError("Invalid investigation request")
        states, repository = StateRepository(session), TicketRepository(session)
        states.require_current(ticket_id, expected_state_version)
        current = repository.current_job_progress(ticket_id, job_id)
        if (current.ticket.type != RECONCILIATION_TYPE or len(current.jobs) != 1
                or current.jobs[0].status != "running" or len(current.jobs[0].steps) != 1
                or current.jobs[0].steps[0] != StepProgress(
                    key=RECONCILIATION_STEP, status="running", step_run_id=step_run_id,
                )):
            raise ValueError("Unexpected investigation progress")
        blocks = ExecutionBlockRepository(session)
        if blocks.get_execution_block(ticket_id) is not None:
            raise ValueError("Investigation is blocked")
        block = blocks.get_execution_block(request.source_ticket_id)
        if (block is None or block.id != request.execution_block_id or block.job_id != request.source_job_id
                or block.source_step_run_id != request.source_step_run_id or block.policy == "retry"
                or (block.policy == "manual" and request.initiated_by != "owner")):
            return None
        blocks.verify_execution_block(request.source_ticket_id, block)
        progress = repository.current_job_progress(request.source_ticket_id, request.source_job_id)
        if progress.ticket.type == RECONCILIATION_TYPE:
            raise ValueError("Nested investigation")
        source = RecoveryRepository(session).reconciliation_source(block, progress)
        if source is None or source.owner.id != request.source_job_attempt_id:
            return None
        state = states.latest(request.source_ticket_id)
        row = session.execute(
            select(JobAttempt, StepRun).join(StepRun, StepRun.job_attempt_id == JobAttempt.id)
            .where(JobAttempt.job_id == job_id, JobAttempt.id == job_attempt_id, StepRun.id == step_run_id,
                   StepRun.status == "running", StepRun.step_key == RECONCILIATION_STEP,
                   StepRun.operation_key == f"{job_id}:{RECONCILIATION_STEP}")
            .with_for_update().execution_options(populate_existing=True)
        ).one()
        JobAttemptRepository.validate_lease_owner(row.JobAttempt, lease_token=lease_token)
        JobAttemptRepository.require_live_lease(row.JobAttempt, session.scalar(select(func.clock_timestamp())))
        number = session.scalar(select(func.count()).select_from(StepRun).where(
            StepRun.operation_key == row.StepRun.operation_key,
        ))
        investigation = Investigation(
            request, tickets[request.source_ticket_id].request_json, block, state.version,
            source.step, step_run_id, row.StepRun.started_at, number,
        )
        return LockedInvestigation(investigation, state, progress, source)

    def apply(
        self, locked: LockedInvestigation, ticket_id: UUID, finding: ReconciliationResult,
        supports_retry: Callable[[str], bool],
    ) -> None:
        """Called only after staging T2's verified audit output and normal Step completion."""
        session = self._session
        investigation, source = locked.investigation, locked.source
        now = session.scalar(select(func.clock_timestamp()))
        if not investigation.matches(finding, now):
            raise ValueError("Evidence does not match interruption")
        state, progress = locked.state, locked.progress
        workflows = self._claims.load_workflows({item.workflow_id for item in progress.jobs})
        job, index = source.job, source.index
        if finding.outcome == "confirmed_completed":
            result = finding.step_result
            target = workflows[job.workflow_id].resolve_transition(source.step.key, result.outcome)
            run = next(r for r in source.runs if r.id == finding.source_step_run_id)
            staged = StagedStepRun(run, state, progress, progress.jobs.index(job), index, target, result, source.step)
            outputs = JobOutputRepository(session).stage_confirmed_outputs(staged)
            repaired = StepRunRepository.project_result(staged, outputs)
            resolution = "confirmed_completed"
        elif finding.outcome == "confirmed_no_effect" and locked.retry_permitted(supports_retry):
            job.steps[index] = StepProgress(key=source.step.key, status="idle")
            repaired = progress
            resolution = "step_retry_allowed"
        else:
            raise ValueError("Investigation does not authorise recovery")

        source.owner.recovery_json = RecoveryResolution(
            resolution=resolution, resolved_at=now, resolved_by="system",
            source_step_run_id=finding.source_step_run_id, reconciliation_ticket_id=ticket_id,
        ).model_dump(mode="json")
        StateRepository(session).stage_next(state, repaired)
        session.flush()
        # Check the complete repaired history using the same rules as the next claim.
        entries = {j.id: ClaimRules.entry_step(workflows[j.workflow_id], j, closing=j.status == "completed")
                   for j in repaired.jobs}
        runs, selected = self._claims.lock_runs_and_outputs(repaired)
        self._claims.check_history(
            repaired, workflows, source.attempts, runs, selected, entries, now,
            supports_retry, self.verify_saved,
        )
        ExecutionBlockRepository(session).clear_execution_block(state.ticket_id, investigation.block)

    @staticmethod
    def verify_saved(
        session: Session, ticket_id: UUID, attempt: JobAttempt, source: StepRun, decision: RecoveryResolution,
    ) -> bool:
        """Recheck persisted proof locally, including during read-only discovery."""
        if (source.status != "failed" or source.ended_at is None or source.ended_at != attempt.ended_at
                or source.error_json != attempt.error_json or source.operation_key != f"{attempt.job_id}:{source.step_key}"):
            return False
        rows = session.execute(
            select(Ticket.request_key, Ticket.request_json, Job.id.label("job_id"), StepRun, JobOutput.value_json)
            .select_from(Ticket).join(TicketType, TicketType.id == Ticket.ticket_type_id)
            .join(Job, Job.ticket_id == Ticket.id).join(JobAttempt, JobAttempt.job_id == Job.id)
            .join(StepRun, StepRun.job_attempt_id == JobAttempt.id)
            .join(JobOutput, JobOutput.produced_by_step_run_id == StepRun.id)
            .where(Ticket.id == decision.reconciliation_ticket_id, TicketType.key == RECONCILIATION_TYPE,
                   StepRun.step_key == RECONCILIATION_STEP, StepRun.status == "completed",
                   JobOutput.job_id == Job.id, JobOutput.key == RECONCILIATION_OUTPUT, JobOutput.type == "value")
            .limit(2).execution_options(populate_existing=True)
        ).all()
        if len(rows) != 1:
            return False
        row = rows[0]
        record = InvestigationRecord.model_validate(row.value_json)
        request, finding, probe = record.request, record.finding, row.StepRun
        if (record.disposition != "applied" or finding is None or record.not_before is not None
                or request.model_dump(mode="json", exclude_none=True) != row.request_json
                or row.request_key != f"{RECONCILIATION_TYPE}:{request.execution_block_id}"
                or request.source_ticket_id != ticket_id or request.source_job_id != attempt.job_id
                or request.source_job_attempt_id != attempt.id or source.job_attempt_id != attempt.id
                or request.source_step_run_id != source.id or decision.source_step_run_id != source.id
                or finding.source_step_run_id != source.id or finding.reconciliation_step_run_id != probe.id
                or probe.operation_key != f"{row.job_id}:{RECONCILIATION_STEP}"
                or not source.ended_at <= probe.started_at <= probe.ended_at <= decision.resolved_at
                or any(item.operation_key != source.operation_key or not probe.started_at <= item.observed_at <= probe.ended_at
                       for item in finding.evidence)):
            return False
        states = StateRepository(session)
        investigation = states.latest(decision.reconciliation_ticket_id)
        corrected = states.at_version(ticket_id, record.source_version + 1)
        if corrected is None or investigation is None:
            return False
        investigation_progress = StateData.model_validate(investigation.data)
        if not any(job.id == row.job_id and step.step_run_id == probe.id and step.status == "completed"
                   for job in investigation_progress.jobs for step in job.steps):
            return False
        progress = StateData.model_validate(corrected.data)
        saved = next((step for job in progress.jobs if job.id == attempt.job_id
                      for step in job.steps if step.key == source.step_key), None)
        if saved is None:
            return False
        if decision.resolution == "step_retry_allowed":
            return finding.outcome == "confirmed_no_effect" and saved.status == "idle"
        if (finding.outcome != "confirmed_completed" or decision.resolution != "confirmed_completed"
                or saved.status != "completed" or saved.step_run_id != source.id
                or saved.outcome != finding.step_result.outcome):
            return False
        latest = StateData.model_validate(states.latest(ticket_id).data)
        if not any(job.id == attempt.job_id and saved in job.steps for job in latest.jobs):
            return False
        expected = finding.step_result.outputs
        if not expected:
            return True
        rows = session.execute(
            select(JobOutput.key, JobOutput.id, JobOutput.value_json, StepRun.id.label("producer_id"),
                   StepRun.operation_key, StepRun.status)
            .join_from(JobOutput, StepRun, JobOutput.produced_by_step_run_id == StepRun.id)
            .where(JobOutput.job_id == attempt.job_id, JobOutput.id.in_(progress.outputs.values()),
                   JobOutput.key.in_(expected))
        ).all()
        return len(rows) == len(expected) and all(
            progress.outputs.get(output.key) == output.id and output.operation_key == source.operation_key
            and (output.producer_id == source.id or output.status == "yielded")
            and JobOutputRepository._json_identity(output.value_json) == JobOutputRepository._json_identity(expected[output.key])
            for output in rows
        )
