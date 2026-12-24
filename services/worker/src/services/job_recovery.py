"""Recovery assessment and guarded cleanup of expired normal attempts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import FinalisedJobAttempt
from backend_core.repositories.recovery import RecoveryRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.state import JobProgress, StateData, StepProgress
from backend_core.schemas.statuses import ExecutionPurpose, ExecutionStatus
from backend_core.schemas.workflow import WorkflowDefinition
from schemas import RecoveryAssessment, RecoveryDisposition

if TYPE_CHECKING:
    from flows.job_flow import RoutingDecision


@dataclass(frozen=True)
class _RecoveryInspection:
    """Private inspection snapshot; ORM records are locked in this transaction."""

    assessment: RecoveryAssessment
    attempt: JobAttempt | None = None
    runs: tuple[StepRun, ...] = ()
    now: datetime | None = None


class _InconsistentExecution(ValueError):
    """Internal, safe diagnostic (never contains raw customer or provider data)."""


# Only executed logical Steps have a selected StepRun.
_RUN_STATUS = {
    "running": "running", "completed": "completed",
    "waiting": "yielded", "failed": "failed",
}


class JobRecoveryService:
    """Classify normal execution recovery across a Ticket, not just its next Job.

    Use a fresh, caller-owned transaction with no pending changes. All
    cooperating writers must acquire the Ticket lock first. Reuse JobFlow's
    pure determine_eligible_step method; never kick off a Flow or call a
    handler here. Findings are snapshots: recheck ownership, lineage,
    policy, evidence, budgets and due time in any later mutation transaction.

    Pending-finalisation recovery closes only the abandoned Attempt after
    its logical Job has reached a saved stopping point. At a Step boundary,
    close the abandoned Attempt and establish a manual block atomically.
    For an unfinished Step, close its expired execution records and establish
    a manual/reconcile block atomically. None of these paths can retry, reset
    a Step, clear a block or recover a reconciliation attempt.
    An existing block takes precedence, including a malformed one. Full
    output/effect verification and historical auditing are later recovery
    stages. Database/connection errors propagate, not quarantine.
    """

    def __init__(
        self,
        session: Session,
        determine_eligible_step: Callable[[WorkflowDefinition, JobProgress], RoutingDecision],
    ):
        self._session = session
        self._blocks = ExecutionBlockRepository(session)
        self._repository = RecoveryRepository(session)
        self._determine_eligible_step = determine_eligible_step

    def assess(self, ticket_id: UUID) -> RecoveryAssessment:
        """Read-only classification; the caller owns the transaction."""
        return self._inspect(ticket_id).assessment

    def finalise_pending_attempt(
        self,
        *,
        ticket_id: UUID,
        job_attempt_id: UUID,
        expected_state_version: int,
    ) -> FinalisedJobAttempt:
        """Close an expired Attempt with a saved completed/waiting/failed Job.

        Reinspect persistent records under the Ticket lock in this transaction;
        a previous assessment does not establish authority. Require the same
        Attempt and State version. The abandoned Attempt ends as failed with
        lease_expired diagnostics, even if its business result was completed
        or waiting. Preserve all StepRuns, outputs and logical progress.

        Use a dedicated clean transaction. The caller must commit on success
        and roll back on error. No handler, retry, lease transfer, block
        clearance or Ticket reopening is performed here.
        """
        return self._finalise_expired_attempt(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id,
            expected_state_version=expected_state_version,
            disposition="expired_attempt_pending_finalisation",
        )

    def finalise_expired_attempt_without_running_step(
        self,
        *,
        ticket_id: UUID,
        job_attempt_id: UUID,
        expected_state_version: int,
    ) -> FinalisedJobAttempt:
        """Close an expired Attempt before the first Step or between Steps.

        Reinspect under the Ticket lock; preserve all logical progress and
        existing StepRuns/outputs. Establish a manual ExecutionBlock in the
        same transaction, until durable recovery budgets and authorised
        continuation exist. No new Attempt or StepRun is created. The caller
        must commit on success and roll back the entire transition on error.
        """
        return self._finalise_expired_attempt(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id,
            expected_state_version=expected_state_version,
            disposition="expired_attempt_without_running_step",
        )

    def finalise_expired_attempt_with_running_step(
        self,
        *,
        ticket_id: UUID,
        job_attempt_id: UUID,
        expected_state_version: int,
    ) -> FinalisedJobAttempt:
        """Close an expired Attempt and its selected unfinished StepRun.

        Keep the logical Job/Step running and preserve the source StepRun ID.
        A failed execution is not evidence of absent business effects. Use
        the pinned recovery policy to choose the block's resolution route:
        reconcile stays reconcile; manual and retry are held for manual
        resolution until durable retry accounting and authorisation exist.
        The caller must commit or roll back all three writes together.
        """
        return self._finalise_expired_attempt(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id,
            expected_state_version=expected_state_version,
            disposition="expired_attempt_with_running_step",
        )

    def _finalise_expired_attempt(
        self,
        *,
        ticket_id: UUID,
        job_attempt_id: UUID,
        expected_state_version: int,
        disposition: RecoveryDisposition,
    ) -> FinalisedJobAttempt:
        if not isinstance(job_attempt_id, UUID):
            raise TypeError("job_attempt_id must be a UUID")
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("expected_state_version must be a positive integer")
        session = self._session
        if session.new or session.dirty or session.deleted:
            raise RuntimeError("A clean Session is required for recovery finalisation")

        inspection = self._inspect(ticket_id)
        finding = inspection.assessment
        if finding.disposition != disposition:
            raise ValueError(f"Recovery finalisation is not permitted: {finding.disposition}")
        if finding.job_attempt_id != job_attempt_id:
            raise ValueError("Recovery JobAttempt mismatch")
        if finding.state_version != expected_state_version:
            raise ValueError("State version mismatch")
        # The private inspection retains the exact ORM rows and DB time from
        # the assessment. Locks remain held; no second history query is needed.
        attempt, now = inspection.attempt, inspection.now
        if attempt is None or now is None or finding.error is None:
            raise RuntimeError("Incomplete locked recovery inspection")
        if disposition == "expired_attempt_pending_finalisation":
            return self._repository.stage_expired_attempt_finalisation(
                attempt, runs=inspection.runs, ended_at=now, error=finding.error,
            )

        if finding.job_id is None or finding.step_key is None:
            raise RuntimeError("Incomplete locked recovery inspection")
        if disposition == "expired_attempt_without_running_step":
            if finding.source_step_run_id is not None:
                raise RuntimeError("Incomplete locked Step-boundary inspection")
            policy = "manual"
            stage = self._repository.stage_expired_attempt_without_running_step
        elif disposition == "expired_attempt_with_running_step":
            if finding.source_step_run_id is None or finding.recovery_config is None:
                raise RuntimeError("Incomplete locked running-Step inspection")
            policy = "reconcile" if finding.recovery_config.policy == "reconcile" else "manual"
            stage = self._repository.stage_expired_attempt_with_running_step
        else:
            raise RuntimeError("Unsupported recovery finalisation disposition")

        block = ExecutionBlock(
            id=uuid4(), job_id=finding.job_id, step_key=finding.step_key,
            source_step_run_id=finding.source_step_run_id,
            error=finding.error, policy=policy, created_at=now,
        )
        return stage(
            attempt, ticket_id=ticket_id, runs=inspection.runs,
            ended_at=now, block=block,
        )

    def _inspect(self, ticket_id: UUID) -> _RecoveryInspection:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(ticket_id, UUID):
            raise TypeError("ticket_id must be a UUID")
        # ORM SELECTs must not implicitly flush writes in an assessment.
        with self._session.no_autoflush:
            return self._assess_locked(ticket_id)

    def _assess_locked(self, ticket_id: UUID) -> _RecoveryInspection:
        try:
            block = self._blocks.get_execution_block(ticket_id, for_update=True)
        except ValidationError:
            return _RecoveryInspection(self._quarantine(ticket_id, None, "invalid_execution_block",
                                    "Persisted execution block cannot be validated."))
        if block is not None:
            return _RecoveryInspection(RecoveryAssessment(
                "execution_blocked", ticket_id, job_id=block.job_id,
                step_key=block.step_key, source_step_run_id=block.source_step_run_id,
                block=block,
            ))

        state, jobs = self._repository.load_plan(ticket_id)
        if state is None:
            if jobs:
                return _RecoveryInspection(self._quarantine(ticket_id, None, "missing_state",
                                        "Persisted Jobs exist without State."))
            # TicketFlowManager must still validate the pinned initialisation
            # plan. A missing State alone is not corruption on a new Ticket.
            return _RecoveryInspection(RecoveryAssessment("not_initialised", ticket_id))

        version = state.version
        try:
            progress = StateData.model_validate(state.data)
        except ValidationError:
            return _RecoveryInspection(self._quarantine(ticket_id, version, "invalid_state",
                                    "Persisted State cannot be validated."))
        if type(version) is not int or version < 1 or progress.ticket.id != ticket_id:
            return _RecoveryInspection(self._quarantine(ticket_id, version, "invalid_state",
                                    "State identity or version is inconsistent."))
        if jobs != {job.id: job.workflow_id for job in progress.jobs}:
            return _RecoveryInspection(self._quarantine(ticket_id, version, "inconsistent_job_plan",
                                    "Persisted Jobs do not match State."))

        workflow_ids = set(jobs.values())
        raw_workflows = self._repository.load_workflows(workflow_ids)
        try:
            workflows = {
                record_id: WorkflowDefinition.model_validate(raw_workflows[record_id])
                for record_id in workflow_ids
            }
        except (KeyError, ValidationError):
            return _RecoveryInspection(self._quarantine(ticket_id, version, "invalid_workflow",
                                    "A pinned Workflow is missing or cannot be validated."))

        try:
            selected, decisions = self._validate_progress(progress, workflows)
            attempts, runs, now = self._repository.load_history(set(jobs), set(selected))
            attempt = self._validate_history(progress, selected, attempts, runs)
            return _RecoveryInspection(
                self._classify(ticket_id, version, progress, decisions, attempt, now),
                attempt=attempt, runs=tuple(runs), now=now,
            )
        except _InconsistentExecution as exc:
            return _RecoveryInspection(self._quarantine(ticket_id, version, "inconsistent_execution", str(exc)))

    def _validate_progress(
        self, progress: StateData, workflows: dict[UUID, WorkflowDefinition],
    ) -> tuple[dict[UUID, tuple[UUID, StepProgress]], dict[UUID, RoutingDecision]]:
        selected: dict[UUID, tuple[UUID, StepProgress]] = {}
        decisions: dict[UUID, RoutingDecision] = {}
        may_advance = True
        for job in progress.jobs:
            if (not may_advance or progress.ticket.status == "open") and job.status != "idle":
                raise _InconsistentExecution("Job progress is out of Ticket execution order.")
            may_advance = may_advance and job.status == "completed" and job.outcome != "declined"
            if job.status == "idle":
                allowed = {"idle"}
            elif job.status == "completed":
                allowed = {"completed", "skipped"}
                if job.outcome == "declined":
                    allowed.add("idle")
            else:
                allowed = {"completed", "skipped", "idle", job.status}
                count = sum(step.status == job.status for step in job.steps)
                if (job.status == "running" and count > 1) or (job.status != "running" and count != 1):
                    raise _InconsistentExecution("Job has inconsistent stopping Step progress.")
            if any(step.status not in allowed for step in job.steps):
                raise _InconsistentExecution("Job and Step statuses are inconsistent.")

            for step in job.steps:
                if step.step_run_id is not None:
                    if step.step_run_id in selected:
                        raise _InconsistentExecution("Duplicate selected StepRun reference.")
                    selected[step.step_run_id] = (job.id, step)

            workflow = workflows[job.workflow_id]
            if [step.key for step in workflow.steps] != [step.key for step in job.steps]:
                raise _InconsistentExecution("Workflow and State steps do not match.")
            # The router normally trusts completed/failed Job summaries.
            # Replay their saved Step results instead of taking that shortcut.
            replay = (
                job.model_copy(update={"status": "running", "outcome": None})
                if job.status in ("completed", "failed") else job
            )
            try:
                decision = self._determine_eligible_step(workflow, replay)
            except ValueError:
                raise _InconsistentExecution("Saved Step outcomes cannot be routed.") from None
            expected = {
                "idle": "ready", "completed": "completed", "waiting": "waiting",
                "failed": "failed", "running": (
                    "recovery_required" if any(step.status == "running" for step in job.steps) else "ready"
                ),
            }[job.status]
            if decision.status != expected:
                raise _InconsistentExecution("Pinned routing and Job progress disagree.")
            if expected == "completed":
                if decision.step is not None or decision.job_outcome != job.outcome:
                    raise _InconsistentExecution("Terminal Job outcome does not match routing.")
                if not any(step.status == "completed" for step in job.steps):
                    raise _InconsistentExecution("Completed Job has no completed Step.")
            else:
                expected_step_status = {
                    "ready": "idle", "recovery_required": "running", "waiting": "waiting", "failed": "failed",
                }[expected]
                index = next((i for i, step in enumerate(workflow.steps) if step == decision.step), None)
                if index is None or job.steps[index].status != expected_step_status:
                    raise _InconsistentExecution("Routing does not select the expected Step.")
                if any(step.status != "idle" for step in job.steps[index + 1:]):
                    raise _InconsistentExecution("Step progress exists beyond the stopping point.")
            decisions[job.id] = decision
        return selected, decisions

    @staticmethod
    def _validate_history(
        progress: StateData, selected: dict[UUID, tuple[UUID, StepProgress]],
        attempts: list[JobAttempt], runs: list[StepRun],
    ) -> JobAttempt | None:
        jobs = {job.id: job for job in progress.jobs}
        attempts_by_id = {attempt.id: attempt for attempt in attempts}
        live = []
        for attempt in attempts:
            if (attempt.job_id not in jobs or attempt.status not in get_args(ExecutionStatus)
                    or attempt.purpose not in get_args(ExecutionPurpose)
                    or (attempt.status == "running") != (attempt.ended_at is None)):
                raise _InconsistentExecution("JobAttempt lifecycle or ownership is inconsistent.")
            if jobs[attempt.job_id].status == "idle":
                raise _InconsistentExecution("Idle Job has existing attempt history.")
            if attempt.status == "running":
                live.append(attempt)
        if len(live) > 1:
            raise _InconsistentExecution("Ticket has multiple unfinished JobAttempts.")
        attempt = live[0] if live else None
        if attempt is not None:
            if attempt.purpose != "execution":
                raise _InconsistentExecution("Reconciliation attempt has no execution block.")
            if attempt.lease_expires_at is None:
                raise _InconsistentExecution("Running JobAttempt has no lease expiry.")

        runs_by_id = {run.id: run for run in runs}
        for run_id, (job_id, step) in selected.items():
            run = runs_by_id.get(run_id)
            owner = attempts_by_id.get(run.job_attempt_id) if run is not None else None
            if (run is None or owner is None or owner.job_id != job_id or run.step_key != step.key
                    or run.status != _RUN_STATUS[step.status] or run.outcome != step.outcome
                    or run.operation_key != f"{job_id}:{step.key}"):
                raise _InconsistentExecution("Selected StepRun lineage does not match State.")
        for run in runs:
            owner = attempts_by_id.get(run.job_attempt_id)
            if (owner is None or run.status not in get_args(ExecutionStatus)
                    or (run.status == "running") != (run.ended_at is None)):
                raise _InconsistentExecution("StepRun lifecycle or ownership is inconsistent.")
            if run.status == "running" and (attempt is None or owner.id != attempt.id):
                raise _InconsistentExecution("Unfinished StepRun has no running owner.")
            if attempt is not None and owner.id == attempt.id and run.id not in selected:
                raise _InconsistentExecution("Current JobAttempt has an unselected StepRun.")

        running_jobs = [job for job in progress.jobs if job.status == "running"]
        if attempt is None:
            if running_jobs:
                raise _InconsistentExecution("Running Job has no unfinished JobAttempt.")
            return None
        job = jobs[attempt.job_id]
        if running_jobs and any(item.id != job.id for item in running_jobs):
            raise _InconsistentExecution("Unfinished JobAttempt belongs to a different Job.")
        index = next(i for i, item in enumerate(progress.jobs) if item.id == job.id)
        if any(item.status != "idle" for item in progress.jobs[index + 1:]):
            raise _InconsistentExecution("Later Job started before the previous attempt ended.")
        if progress.ticket.status == "closed" and job.status == "running":
            raise _InconsistentExecution("Closed Ticket contains unresolved normal execution.")
        current_run_ids = {run.id for run in runs if run.job_attempt_id == attempt.id}
        job_run_ids = {step.step_run_id for step in job.steps if step.step_run_id is not None}
        if attempt.attempt_no == 1 and current_run_ids != job_run_ids:
            raise _InconsistentExecution("First JobAttempt history does not cover State.")
        if job.status in ("completed", "waiting", "failed"):
            last = next((step for step in reversed(job.steps) if step.step_run_id is not None), None)
            if last is None or last.status != job.status or last.step_run_id not in current_run_ids:
                raise _InconsistentExecution("Job stopping result does not belong to the unfinished attempt.")
        return attempt

    @staticmethod
    def _classify(
        ticket_id: UUID, version: int, progress: StateData,
        decisions: dict[UUID, RoutingDecision], attempt: JobAttempt | None,
        now: datetime,
    ) -> RecoveryAssessment:
        if attempt is None:
            return RecoveryAssessment("recovery_not_required", ticket_id, state_version=version)
        details = dict(state_version=version, job_id=attempt.job_id,
                       job_attempt_id=attempt.id, lease_expires_at=attempt.lease_expires_at)
        if attempt.lease_expires_at > now:
            return RecoveryAssessment("active_lease", ticket_id, **details)

        job = next(item for item in progress.jobs if item.id == attempt.job_id)
        decision = decisions[job.id]
        details["error"] = ErrorData(code="lease_expired", message="Execution lease has expired.")
        if job.status in ("completed", "waiting", "failed"):
            # Keep durable business results. Later recovery closes only the
            # abandoned Attempt; the finding never reopens a closed Ticket.
            last = next(step for step in reversed(job.steps) if step.step_run_id is not None)
            return RecoveryAssessment("expired_attempt_pending_finalisation", ticket_id, **details,
                                      step_key=last.key, source_step_run_id=last.step_run_id)
        if decision.status == "recovery_required":
            step = next(item for item in job.steps if item.key == decision.step.key)
            return RecoveryAssessment("expired_attempt_with_running_step", ticket_id, **details,
                                      step_key=step.key, source_step_run_id=step.step_run_id,
                                      recovery_config=decision.step.get_recovery_config())
        # No active StepRun: use a separate claim/start budget later, not
        # the next Step's crash replay budget. Do not reset or start it here.
        return RecoveryAssessment("expired_attempt_without_running_step", ticket_id, **details,
                                  step_key=decision.step.key)

    @staticmethod
    def _quarantine(
        ticket_id: UUID, version: int | None, code: str, message: str,
    ) -> RecoveryAssessment:
        return RecoveryAssessment("quarantine_required", ticket_id, state_version=version,
                                  error=ErrorData(code=code, message=message))
