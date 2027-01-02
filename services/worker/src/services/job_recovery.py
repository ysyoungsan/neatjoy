"""Recovery discovery, assessment and guarded cleanup of expired normal attempts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.claim import ClaimRules
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import FinalisedJobAttempt
from backend_core.repositories.reconciliation import ReconciliationRepository
from backend_core.repositories.recovery import RecoveryCandidate, RecoveryDiscoveryPage, RecoveryRepository
from backend_core.repositories.ticket import InactiveTicketType
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.reconciliation import RECONCILIATION_TYPE
from backend_core.schemas.state import JobProgress, StateData, StepProgress
from backend_core.schemas.statuses import ExecutionStatus
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from backend_core.services.ticket_service import TicketService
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
    step: StepDefinition | None = None
    ticket_type: str | None = None


@dataclass(frozen=True)
class _LockedRecoveryPlan:
    """Validated latest State and routing under the Ticket lock."""

    state: State
    workflows: dict[UUID, WorkflowDefinition]
    progress: StateData
    selected: dict[UUID, tuple[UUID, StepProgress]]
    decisions: dict[UUID, RoutingDecision]


class _InconsistentExecution(ValueError):
    """Internal, safe diagnostic (never contains raw customer or provider data)."""


# Only executed logical Steps have a selected StepRun.
_RUN_STATUS = {
    "running": "running", "completed": "completed",
    "waiting": "yielded", "failed": "failed",
}


class JobRecoveryService:
    """Inspect execution history and close expired leases under the Ticket lock.

    A saved stopping result needs only ownership cleanup. Unresolved work
    stays blocked for a separate resolution. This service never claims a
    Job, starts a StepRun or dispatches a handler.
    """

    def __init__(
        self,
        session: Session,
        determine_eligible_step: Callable[[WorkflowDefinition, JobProgress], RoutingDecision],
        *, supports_retry: Callable[[str], bool] | None = None,
        automatic_reconciliation: bool = True,
        messaging: MessagingConfig = DEFAULT_MESSAGING,
    ):
        self._session = session
        self._blocks = ExecutionBlockRepository(session)
        self._repository = RecoveryRepository(session)
        self._determine_eligible_step = determine_eligible_step
        self._supports_retry = supports_retry
        self._automatic_reconciliation = automatic_reconciliation
        self._messaging = messaging

    def discover_candidates(
        self, *, limit: int, after_ticket_id: UUID | None = None,
    ) -> RecoveryDiscoveryPage:
        """Find possible work without locking. Reassess each identity in a fresh transaction."""
        return self._repository.discover_candidates(limit=limit, after_ticket_id=after_ticket_id)

    def assess(self, ticket_id: UUID) -> RecoveryAssessment:
        """Read-only classification; the caller owns the transaction."""
        return self._inspect(ticket_id).assessment

    def recover_candidate(
        self, candidate: RecoveryCandidate,
    ) -> Literal["no_work", "resolved", "delayed", "manual", "reconcile", "requested"]:
        """Recheck one discovery identity in a fresh transaction. The caller commits."""
        self._require_clean_session()
        if candidate.kind == "reconcile":
            return self._request_reconciliation(candidate.ticket_id, candidate.block_id)

        inspection = self._inspect(candidate.ticket_id)
        finding = inspection.assessment
        if finding.disposition == "quarantine_required":
            raise ValueError("Recovery requires investigation")
        if candidate.kind == "retry":
            block = finding.block
            if (block is None or block.policy != "retry" or block.id != candidate.block_id
                    or block.source_step_run_id is None):
                return "no_work"
            self._resolve_locked_step_retry(candidate.ticket_id, block)
            return "resolved"

        # A competing Worker can renew, finish or replace the Attempt between
        # discovery and this lock, even without changing the State version.
        if (candidate.kind != "expired_attempt" or candidate.job_attempt_id is None
                or finding.job_attempt_id != candidate.job_attempt_id or finding.disposition == "active_lease"):
            return "no_work"
        _, block = self._stage_expired_attempt(inspection)
        if block is None:
            return "resolved"
        if block.policy == "reconcile":
            return self._request_reconciliation(candidate.ticket_id, block.id)
        return "delayed" if block.policy == "retry" else "manual"

    def _request_reconciliation(
        self, ticket_id: UUID, block_id: UUID | None,
    ) -> Literal["no_work", "reconcile", "requested"]:
        if block_id is None or not self._automatic_reconciliation:
            return "no_work"
        try:
            ticket = TicketService(self._session, messaging=self._messaging).create_reconciliation_ticket(
                ticket_id=ticket_id, block_id=block_id, initiated_by="system",
            )
        except InactiveTicketType:
            # Keep a newly staged hold durable. Discovery retries after setup.
            return "reconcile"
        return "requested" if ticket is not None else "no_work"

    def _require_clean_session(self) -> None:
        if self._session.new or self._session.dirty or self._session.deleted:
            raise RuntimeError("A clean Session is required for recovery finalisation")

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

        Record the release on this Attempt. Normal execution can then
        claim the same State version and recheck the next idle Step.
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

        Authorise a safe immediate retry or retain the exact block for
        delayed retry, reconciliation or owner review. Never dispatch a Step.
        """
        return self._finalise_expired_attempt(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id,
            expected_state_version=expected_state_version,
            disposition="expired_attempt_with_running_step",
        )

    def resolve_step_retry(self, *, ticket_id: UUID, block_id: UUID) -> int:
        """Recheck a due Step block under lock and return the repaired State version."""
        if not isinstance(ticket_id, UUID) or not isinstance(block_id, UUID):
            raise TypeError("ticket_id and block_id must be UUIDs")
        self._require_clean_session()
        block = self._blocks.get_execution_block(ticket_id, for_update=True)
        if block is None or block.id != block_id or block.policy != "retry" or block.source_step_run_id is None:
            raise ValueError("Expected Step retry block is no longer present")
        return self._resolve_locked_step_retry(ticket_id, block)

    def _resolve_locked_step_retry(self, ticket_id: UUID, block: ExecutionBlock) -> int:
        plan = self._load_locked_plan(ticket_id)
        if isinstance(plan, RecoveryAssessment):
            raise ValueError(f"Step retry is not permitted: {plan.disposition}")
        return self._repository.resolve_step_retry(
            block=block, state=plan.state, progress=plan.progress, workflows=plan.workflows,
            supports_retry=self._supports_retry,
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
        self._require_clean_session()
        inspection = self._inspect(ticket_id)
        finding = inspection.assessment
        if finding.disposition != disposition:
            raise ValueError(f"Recovery finalisation is not permitted: {finding.disposition}")
        if finding.job_attempt_id != job_attempt_id:
            raise ValueError("Recovery JobAttempt mismatch")
        if finding.state_version != expected_state_version:
            raise ValueError("State version mismatch")
        result, _ = self._stage_expired_attempt(inspection)
        return result

    def _stage_expired_attempt(
        self, inspection: _RecoveryInspection,
    ) -> tuple[FinalisedJobAttempt, ExecutionBlock | None]:
        """Apply one locked assessment and report any remaining hold."""
        finding = inspection.assessment
        ticket_id, disposition = finding.ticket_id, finding.disposition
        attempt, now = inspection.attempt, inspection.now
        if attempt is None or now is None or finding.error is None:
            raise RuntimeError("Incomplete locked recovery inspection")
        if disposition in ("expired_attempt_pending_finalisation", "expired_attempt_without_running_step"):
            if disposition == "expired_attempt_without_running_step" and (
                finding.job_id is None or finding.step_key is None or finding.source_step_run_id is not None
            ):
                raise RuntimeError("Incomplete locked Step-boundary inspection")
            return self._repository.stage_ownership_release(
                attempt, runs=inspection.runs, ended_at=now, error=finding.error,
                stopping_point=disposition == "expired_attempt_pending_finalisation",
            ), None

        if (disposition != "expired_attempt_with_running_step" or finding.job_id is None
                or finding.step_key is None or finding.source_step_run_id is None or finding.recovery_config is None):
            raise RuntimeError("Incomplete locked running-Step inspection")

        step = inspection.step
        if step is None or step.key != finding.step_key:
            raise RuntimeError("Missing interrupted Step definition")
        policy = finding.recovery_config.policy
        not_before = None
        if policy == "reconcile" and (
            not self._automatic_reconciliation or inspection.ticket_type == RECONCILIATION_TYPE
        ):
            policy = "manual"
        if policy == "retry":
            # Only prior failures followed by a new run of this operation can
            # consume a retry. Recheck their exact decisions before release.
            used = sum(run.status == "failed" and run.operation_key == f"{attempt.job_id}:{step.key}"
                       for run in inspection.runs)
            if not ClaimRules.can_retry_step(step, used, self._supports_retry):
                policy = "manual"
            elif finding.recovery_config.retry_delay_seconds:
                try:
                    not_before = now + timedelta(seconds=finding.recovery_config.retry_delay_seconds)
                except OverflowError:
                    # An unrepresentable delay must never become an immediate retry.
                    policy = "manual"
        block = ExecutionBlock(
            id=uuid4(), job_id=finding.job_id, step_key=step.key,
            source_step_run_id=finding.source_step_run_id,
            error=finding.error, policy=policy, created_at=now, not_before=not_before,
        )
        result = self._repository.stage_expired_attempt_with_running_step(
            attempt, ticket_id=ticket_id, runs=inspection.runs, ended_at=now, block=block,
        )
        if block.policy == "retry" and block.not_before is None:
            self.resolve_step_retry(ticket_id=ticket_id, block_id=block.id)
            return result, None
        return result, block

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

        plan = self._load_locked_plan(ticket_id)
        if isinstance(plan, RecoveryAssessment):
            return _RecoveryInspection(plan)
        try:
            attempts, runs, now = self._repository.load_history(
                {job.id for job in plan.progress.jobs}, set(plan.selected),
            )
            attempt = self._validate_history(plan.progress, plan.selected, attempts, runs, now)
            finding = self._classify(ticket_id, plan.state.version, plan.progress, plan.decisions, attempt, now)
            step = plan.decisions[attempt.job_id].step if attempt else None
            return _RecoveryInspection(
                finding, attempt=attempt, runs=tuple(runs), now=now, step=step, ticket_type=plan.progress.ticket.type,
            )
        except _InconsistentExecution as exc:
            return _RecoveryInspection(self._quarantine(
                ticket_id, plan.state.version, "inconsistent_execution", str(exc),
            ))

    def _load_locked_plan(self, ticket_id: UUID) -> _LockedRecoveryPlan | RecoveryAssessment:
        """Shared State/Workflow validation after the caller locks Ticket."""
        state, jobs = self._repository.load_plan(ticket_id)
        if state is None:
            if jobs:
                return self._quarantine(ticket_id, None, "missing_state",
                                        "Persisted Jobs exist without State.")
            # TicketFlowManager must still validate the pinned initialisation
            # plan. A missing State alone is not corruption on a new Ticket.
            return RecoveryAssessment("not_initialised", ticket_id)

        version = state.version
        try:
            progress = StateData.model_validate(state.data)
        except ValidationError:
            return self._quarantine(ticket_id, version, "invalid_state",
                                    "Persisted State cannot be validated.")
        if type(version) is not int or version < 1 or progress.ticket.id != ticket_id:
            return self._quarantine(ticket_id, version, "invalid_state",
                                    "State identity or version is inconsistent.")
        if jobs != {job.id: job.workflow_id for job in progress.jobs}:
            return self._quarantine(ticket_id, version, "inconsistent_job_plan",
                                    "Persisted Jobs do not match State.")

        workflow_ids = set(jobs.values())
        raw_workflows = self._repository.load_workflows(workflow_ids)
        try:
            workflows = {
                record_id: WorkflowDefinition.model_validate(raw_workflows[record_id])
                for record_id in workflow_ids
            }
        except (KeyError, ValidationError):
            return self._quarantine(ticket_id, version, "invalid_workflow",
                                    "A pinned Workflow is missing or cannot be validated.")

        try:
            selected, decisions = self._validate_progress(progress, workflows)
        except _InconsistentExecution as exc:
            return self._quarantine(ticket_id, version, "inconsistent_execution", str(exc))
        return _LockedRecoveryPlan(state, workflows, progress, selected, decisions)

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

    def _validate_history(
        self, progress: StateData, selected: dict[UUID, tuple[UUID, StepProgress]],
        attempts: list[JobAttempt], runs: list[StepRun], now: datetime,
    ) -> JobAttempt | None:
        jobs = {job.id: job for job in progress.jobs}
        attempts_by_id = {attempt.id: attempt for attempt in attempts}
        live = []
        for attempt in attempts:
            if (attempt.job_id not in jobs or attempt.status not in get_args(ExecutionStatus)
                    or (attempt.status == "running") != (attempt.ended_at is None)):
                raise _InconsistentExecution("JobAttempt lifecycle or ownership is inconsistent.")
            if jobs[attempt.job_id].status == "idle":
                raise _InconsistentExecution("Idle Job has existing attempt history.")
            if attempt.status == "running":
                live.append(attempt)
        if len(live) > 1:
            raise _InconsistentExecution("Ticket has multiple unfinished JobAttempts.")
        attempt = live[0] if live else None
        if attempt is not None and attempt.lease_expires_at is None:
            raise _InconsistentExecution("Running JobAttempt has no lease expiry.")

        runs_by_id = {run.id: run for run in runs}
        confirmed = set()
        for owner in attempts:
            if not (owner.recovery_json or {}).get("reconciliation_ticket_id"):
                continue
            try:
                decision = ClaimRules.read_recovery_resolution(owner, now)
                source = runs_by_id.get(decision.source_step_run_id)
                if source is None or not ReconciliationRepository.verify_saved(
                    self._session, progress.ticket.id, owner, source, decision,
                ):
                    raise ValueError("Missing reconciliation proof")
            except ValueError:
                raise _InconsistentExecution("Invalid saved reconciliation evidence.") from None
            if decision.resolution == "confirmed_completed":
                confirmed.add(source.id)

        for run_id, (job_id, step) in selected.items():
            run = runs_by_id.get(run_id)
            owner = attempts_by_id.get(run.job_attempt_id) if run is not None else None
            if (run is None or owner is None or owner.job_id != job_id or run.step_key != step.key
                    or run.operation_key != f"{job_id}:{step.key}"):
                raise _InconsistentExecution("Selected StepRun lineage does not match State.")
            if run_id in confirmed and step.status == "completed":
                continue
            if run.status != _RUN_STATUS[step.status] or run.outcome != step.outcome:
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
                # A boundary release leaves the running Job on the same State
                # version. Only the latest Attempt can authorise continuation.
                try:
                    previous = ClaimRules.check_attempts(progress, running_jobs[0], attempts)
                    decision = ClaimRules.read_recovery_resolution(previous, now) if previous is not None else None
                except ValueError:
                    raise _InconsistentExecution("Running Job has no unfinished JobAttempt or valid release.") from None
                if (progress.ticket.status != "in_progress" or previous is None or decision is None
                        or decision.resolution not in (
                            "expired_ownership_released", "step_retry_allowed", "confirmed_completed",
                        )):
                    raise _InconsistentExecution("Invalid ownership release for running Job.")
                own = [run for run in runs if run.job_attempt_id == previous.id]
                if decision.resolution == "confirmed_completed":
                    source = runs_by_id.get(decision.source_step_run_id)
                    if source not in own or source.id not in selected or selected[source.id][1].status != "completed":
                        raise _InconsistentExecution("Missing confirmed Step progress.")
                    own.remove(source)
                if decision.resolution == "step_retry_allowed":
                    source = next((run for run in own if run.id == decision.source_step_run_id), None)
                    if (source is None or source.status != "failed"
                            or (source.error_json or {}).get("code") != "lease_expired"
                            or source.operation_key != f"{previous.job_id}:{source.step_key}"
                            or not any(s.key == source.step_key and s.status == "idle" for s in running_jobs[0].steps)):
                        raise _InconsistentExecution("Invalid Step retry resolution.")
                    own.remove(source)
                if any(run.status != "completed" or run.id not in selected for run in own):
                    raise _InconsistentExecution("Invalid ownership release for running Job.")
            return None
        numbers = [a.attempt_no for a in attempts if a.job_id == attempt.job_id]
        if attempt.attempt_no != len(numbers) or attempt.attempt_no != max(numbers):
            raise _InconsistentExecution("Unfinished JobAttempt is out of sequence.")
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
        # No StepRun was interrupted at this boundary.
        return RecoveryAssessment("expired_attempt_without_running_step", ticket_id, **details,
                                  step_key=decision.step.key)

    @staticmethod
    def _quarantine(
        ticket_id: UUID, version: int | None, code: str, message: str,
    ) -> RecoveryAssessment:
        return RecoveryAssessment("quarantine_required", ticket_id, state_version=version,
                                  error=ErrorData(code=code, message=message))
