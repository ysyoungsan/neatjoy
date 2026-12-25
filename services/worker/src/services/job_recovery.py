"""Recovery assessment and guarded cleanup of expired normal attempts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import (
    ClaimedJobAttempt, FinalisedJobAttempt, JobAttemptRepository,
)
from backend_core.repositories.recovery import RecoveryRepository
from backend_core.repositories.recovery_action import RecoveryActionRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryActionKind
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.state import JobProgress, StateData, StepProgress
from backend_core.schemas.statuses import ExecutionPurpose, ExecutionStatus
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from config import RecoveryBudgetConfig
from handlers.registry import HandlerRegistry
from schemas import RecoveryAssessment, RecoveryBudgetAssessment, RecoveryDisposition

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


@dataclass(frozen=True)
class _LockedRecoveryPlan:
    """Validated persistent State and routing under the Ticket/State locks."""

    version: int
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
    """Classify normal execution recovery across a Ticket, not just its next Job.

    Use a fresh, caller-owned transaction with no pending changes. All
    cooperating writers must acquire the Ticket lock first. Reuse JobFlow's
    pure determine_eligible_step method; never kick off a Flow or call a
    handler here. Findings are snapshots: recheck ownership, lineage,
    policy, evidence, budgets and due time in any later mutation transaction.

    Pending-finalisation recovery closes only the abandoned Attempt after
    its logical Job has reached a saved stopping point. At a Step boundary,
    close the abandoned Attempt and establish a block atomically; schedule
    a Job reclaim only when its independent budget has capacity.
    For an unfinished Step, close its expired execution records and establish
    a block atomically. Schedule a Step retry only for a pinned retry policy,
    an explicitly retry-safe handler and available Step budget. Without a
    registry, unknown or unsafe handlers stay on manual hold. A reconcile
    policy requires a registered reconciliation handler and independent
    reconciliation budget; otherwise establish a manual block. None of these
    scheduling paths executes a retry or probe, resets a Step or clears a
    block. The separate Job reclaim authorisation establishes new normal
    ownership and clears only its matched retry block atomically.
    An existing block takes precedence in ordinary assessment, including a
    malformed one. Full output/effect verification and historical auditing
    are later recovery stages. Database/connection errors propagate.
    """

    def __init__(
        self,
        session: Session,
        determine_eligible_step: Callable[[WorkflowDefinition, JobProgress], RoutingDecision],
        *,
        budget_config: RecoveryBudgetConfig | None = None,
        handler_registry: HandlerRegistry | None = None,
    ):
        if budget_config is not None and not isinstance(budget_config, RecoveryBudgetConfig):
            raise TypeError("budget_config must be RecoveryBudgetConfig")
        if handler_registry is not None and not isinstance(handler_registry, HandlerRegistry):
            raise TypeError("handler_registry must be HandlerRegistry")
        self._budget_config = budget_config if budget_config is not None else RecoveryBudgetConfig()
        self._handlers = handler_registry
        self._session = session
        self._blocks = ExecutionBlockRepository(session)
        self._repository = RecoveryRepository(session)
        self._actions = RecoveryActionRepository(session)
        self._attempts = JobAttemptRepository(session)
        self._determine_eligible_step = determine_eligible_step

    def assess(self, ticket_id: UUID) -> RecoveryAssessment:
        """Read-only classification; the caller owns the transaction."""
        return self._inspect(ticket_id).assessment

    def assess_recovery_budget(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        kind: RecoveryActionKind,
        step_key: str | None = None,
    ) -> RecoveryBudgetAssessment:
        """Inspect numerical budget capacity in the caller's transaction.

        Lock Ticket first and obtain the pinned definition from persistence,
        never from a caller-supplied configuration. Job reclaims are Job-wide;
        Step retries and reconciliation require an existing pinned Step.
        A manual or reconciliation hold does not become executable merely
        because this method reports capacity. This is a budget observation,
        not a full recovery assessment, eligibility decision or claim.

        Use a clean Session and roll back on error. For an authorisation
        decision, keep the Ticket lock through the later mutation/commit and
        recheck all other recovery preconditions in that same transaction.
        A finding from an earlier transaction is never sufficient authority.
        No schedule, block or execution history is written by this method.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(ticket_id, UUID) or not isinstance(job_id, UUID):
            raise TypeError("ticket_id and job_id must be UUIDs")
        if kind not in get_args(RecoveryActionKind):
            raise ValueError("Invalid RecoveryAction kind")
        if kind == "job_reclaim":
            if step_key is not None:
                raise ValueError("Job reclaim budget is Job-wide; omit step_key")
        elif not isinstance(step_key, str) or not 1 <= len(step_key) <= 100:
            raise ValueError("Step recovery budget requires a valid step_key")
        if session.new or session.dirty or session.deleted:
            raise RuntimeError("A clean Session is required for recovery budget assessment")

        with session.no_autoflush:
            # Reuse the existing Ticket lock. Invalid non-null blocks fail
            # closed, but valid blocks are not changed or used as authority.
            self._blocks.get_execution_block(ticket_id, for_update=True)
            step = None
            if kind != "job_reclaim":
                raw = self._repository.load_job_workflow(ticket_id, job_id)
                if raw is None:
                    raise LookupError("Pinned Workflow not found for Ticket and Job")
                workflow = WorkflowDefinition.model_validate(raw)
                step = next((item for item in workflow.steps if item.key == step_key), None)
                if step is None:
                    raise ValueError("Step does not exist in pinned Workflow")
            return self._assess_locked_budget(
                ticket_id=ticket_id, job_id=job_id, kind=kind, step=step,
            )

    def _assess_locked_budget(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        kind: RecoveryActionKind,
        step: StepDefinition | None,
    ) -> RecoveryBudgetAssessment:
        """Reuse with a freshly verified pinned Step under the Ticket lock.

        Scheduling and authorisation coordinators can use their already
        validated StepDefinition here; do not re-read the Workflow or pass
        an untrusted Step. The caller must have flushed prior action writes.
        """
        settings = self._budget_config
        if kind == "job_reclaim" and step is None:
            limit, delay = settings.claim_max_retries, settings.claim_retry_delay_seconds
        elif kind == "step_retry" and step is not None:
            config = step.get_recovery_config()
            limit, delay = config.max_retries, config.retry_delay_seconds
        elif kind == "reconciliation" and step is not None:
            # Independent numerical budget; the pinned policy and evidence
            # determine whether reconciliation (or a later retry) is legal.
            limit = settings.reconciliation_max_attempts
            delay = settings.reconciliation_delay_seconds
        else:
            raise ValueError("Recovery budget kind and Step scope do not match")

        step_key = step.key if step is not None else None
        authorised = self._actions.count_authorised_actions(
            ticket_id=ticket_id, job_id=job_id, kind=kind, step_key=step_key,
        )
        if type(authorised) is not int or authorised < 0:
            raise RuntimeError("Invalid authorised recovery action count")
        return RecoveryBudgetAssessment(
            ticket_id=ticket_id, job_id=job_id, kind=kind, step_key=step_key,
            max_actions=limit, authorised_actions=authorised, delay_seconds=delay,
        )

    def authorise_job_reclaim(
        self,
        *,
        ticket_id: UUID,
        action_id: UUID,
        execution_block_id: UUID,
        job_attempt_id: UUID,
        lease_token: UUID,
        worker_id: str,
        expected_state_version: int,
        lease_duration_seconds: int,
    ) -> ClaimedJobAttempt:
        """Authorise one due Job reclaim without running a Step or changing State.

        Re-read all authority under the Ticket lock. IDs and the lease token
        for the new attempt are caller-allocated and must remain available to
        investigate ambiguous commits. This operation accepts only a pending
        job_reclaim action matching the current block generation. It never
        turns an arbitrary/manual hold into an execution claim.

        The caller MUST use a fresh transaction, roll back on ANY exception
        (including after a flush), and commit all writes before execution.
        Reconfirm live ownership after commit; the returned snapshot is not
        proof of commit or permission to use an expired lease. Rejections
        leave the existing schedule/block unchanged; cancellation/manual
        resolution of obsolete actions is a separate operation.
        """
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")
        for name, value in (("action_id", action_id), ("execution_block_id", execution_block_id)):
            if not isinstance(value, UUID):
                raise TypeError(f"{name} must be a UUID")
        duration = self._attempts.validate_claim_request(
            ticket_id=ticket_id, job_attempt_id=job_attempt_id, lease_token=lease_token,
            worker_id=worker_id, expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds,
        )
        if session.new or session.dirty or session.deleted:
            raise RuntimeError("A clean Session is required for recovery authorisation")

        with session.no_autoflush:
            block = self._blocks.get_execution_block(ticket_id, for_update=True)
            if (block is None or block.id != execution_block_id or block.policy != "retry"
                    or block.source_step_run_id is not None or block.error.code != "lease_expired"):
                raise ValueError("Execution block does not permit Job reclaim")
            # All cooperating writers lock the Ticket first. This snapshot is
            # stable under that lock; authorise_action later locks/rechecks
            # the action row, after State and execution-history locks.
            action = self._actions.get_action(ticket_id=ticket_id, action_id=action_id)
            if action is None:
                raise LookupError("RecoveryAction not found for Ticket")
            if action.kind != "job_reclaim":
                raise ValueError("RecoveryAction is not a Job reclaim")
            if action.authorised_at is not None or action.cancelled_at is not None:
                raise ValueError("RecoveryAction is not pending")
            if (action.execution_block_id != block.id or action.job_id != block.job_id
                    or action.step_key != block.step_key or action.source_step_run_id is not None
                    or action.created_at < block.created_at):
                raise ValueError("RecoveryAction does not match execution block")

            plan = self._load_locked_plan(ticket_id)
            if isinstance(plan, RecoveryAssessment):
                raise ValueError(f"Job reclaim is not permitted: {plan.disposition}")
            if plan.version != expected_state_version:
                raise ValueError("State version mismatch")
            progress = plan.progress
            if progress.ticket.status != "in_progress":
                raise ValueError("Ticket is not in_progress")
            decision = plan.decisions.get(action.job_id)
            if (decision is None or decision.status != "ready" or decision.step is None
                    or decision.step.key != action.step_key):
                raise ValueError("Job reclaim does not match the eligible idle Step")
            attempts, runs, now = self._repository.load_history(
                {job.id for job in progress.jobs}, set(plan.selected),
                full_history_job_id=action.job_id,
            )
            self._validate_history(
                progress, plan.selected, attempts, runs, reclaim_job_id=action.job_id,
            )
            source = self._validate_reclaim_source(
                progress, block, action, attempts, runs, now,
                job_attempt_id=job_attempt_id, lease_token=lease_token,
            )
            # Honour the persisted schedule even if the configured delay
            # changed; current limits are rechecked below.
            if now < action.not_before:
                raise ValueError("RecoveryAction is not due")
            budget = self._assess_locked_budget(
                ticket_id=ticket_id, job_id=action.job_id, kind="job_reclaim", step=None,
            )
            if budget.exhausted:
                raise ValueError("Job reclaim budget is exhausted")

        # All decision checks passed. These repositories flush in dependency
        # order but never commit. Keep the block until target ownership and
        # durable authorisation exist in the SAME transaction.
        claim = self._attempts.stage_reclaimed_attempt(
            source=source, progress=progress, state_version=plan.version,
            job_attempt_id=job_attempt_id, lease_token=lease_token, worker_id=worker_id,
            duration=duration, not_before=action.not_before,
        )
        authorised = self._actions.authorise_action(
            ticket_id=ticket_id, action_id=action_id, execution_block_id=execution_block_id,
            target_job_attempt_id=claim.job_attempt_id,
        )
        if authorised != action.model_copy(update={
            "authorised_at": authorised.authorised_at, "target_job_attempt_id": claim.job_attempt_id,
        }):
            raise ValueError("RecoveryAction changed during Job reclaim")
        # Detect an already-expired (or clock-regressed) new lease before
        # removing the guard. The caller must still recheck after commit.
        if (authorised.authorised_at is None
                or not claim.lease_expires_at - duration <= authorised.authorised_at < claim.lease_expires_at):
            raise ValueError("New Job reclaim lease is not valid at authorisation")
        self._blocks.clear_execution_block(ticket_id, block)
        return claim

    @staticmethod
    def _validate_reclaim_source(
        progress: StateData, block: ExecutionBlock, action: RecoveryActionData,
        attempts: list[JobAttempt], runs: list[StepRun], now: datetime,
        *, job_attempt_id: UUID, lease_token: UUID,
    ) -> JobAttempt:
        """Validate ended boundary history, rather than replay an old Step."""
        if any(attempt.id == job_attempt_id or attempt.lease_token == lease_token
               for attempt in attempts):
            raise ValueError("Job reclaim requires a fresh attempt ID and lease token")
        history = [attempt for attempt in attempts if attempt.job_id == action.job_id]
        source = next((attempt for attempt in history if attempt.id == action.source_job_attempt_id), None)
        if source is None:
            raise ValueError("Source JobAttempt does not belong to the Job")
        numbers = [attempt.attempt_no for attempt in history]
        if (any(type(number) is not int or number < 1 for number in numbers)
                or len(numbers) != len(set(numbers)) or source.attempt_no != max(numbers)
                or source.attempt_no >= 2_147_483_647):
            raise ValueError("Job reclaim requires a valid latest source JobAttempt")
        if (source.purpose != "execution" or source.status != "failed"
                or source.ended_at != block.created_at or source.lease_expires_at is None
                or not source.started_at <= source.lease_expires_at <= source.ended_at <= now
                or source.error_json != block.error.model_dump(mode="json")):
            raise ValueError("Source JobAttempt does not match the expired boundary block")

        # Attempts are serial ownership generations. The old business effect
        # might outlive a lease, but persisted execution times must agree.
        ordered = sorted(history, key=lambda attempt: attempt.attempt_no)
        if any(attempt.ended_at is None or not attempt.started_at <= attempt.ended_at <= now
               for attempt in ordered) or any(
                   before.ended_at > after.started_at for before, after in zip(ordered, ordered[1:])
               ):
            raise ValueError("Job reclaim attempt history times are inconsistent")
        owners = {attempt.id: attempt for attempt in history}
        job = next(item for item in progress.jobs if item.id == action.job_id)
        steps = {step.key: step for step in job.steps}
        for run in runs:
            owner = owners.get(run.job_attempt_id)
            if owner is None:
                continue
            step = steps.get(run.step_key)
            # A reclaim can resume an untouched Step only. Full history of
            # this Job catches an earlier unselected run of an idle/skipped
            # Step; do not interpret that history as a safe first execution.
            if (step is None or step.status != "completed" or run.ended_at is None
                    or not owner.started_at <= run.started_at <= run.ended_at <= owner.ended_at
                    or run.operation_key != f"{action.job_id}:{run.step_key}"):
                raise ValueError("Job reclaim has inconsistent historical StepRun lineage")
            if owner.id == source.id:
                if run.status != "completed" or run.id != step.step_run_id or run.error_json is not None:
                    raise ValueError("Source JobAttempt has non-completed or unselected StepRun history")
        return source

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
        existing StepRuns/outputs. If the Job reclaim budget has capacity,
        establish a retry block and a pending job_reclaim RecoveryAction;
        otherwise establish a manual block. Both outcomes close only the
        expired Attempt. No budget is consumed and no new execution is
        created. The caller must commit all writes together on success and
        roll back the entire transition on error, including a failed schedule.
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
        the pinned recovery policy to choose the block's resolution route.
        A retry policy requires a retry-safe handler and available budget to
        schedule a pending step_retry action; otherwise retain a manual hold.
        A reconcile policy requires a separate reconciliation handler and
        available reconciliation budget to schedule a pending reconciliation
        action; otherwise establish a manual hold, not a Step retry. No new
        execution or budget consumption occurs. Recheck effect safety,
        handler capability, ownership and budget at future authorisation.
        The caller must commit all writes together or roll back the entire
        transition, including a failed schedule.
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
        budget = None
        if disposition == "expired_attempt_without_running_step":
            if finding.source_step_run_id is not None:
                raise RuntimeError("Incomplete locked Step-boundary inspection")
            # The inspection already holds the Ticket, State and history
            # locks. This is Job-wide capacity, not the next Step's retry
            # policy or budget. Do not repeat assessment or Workflow reads.
            budget = self._assess_locked_budget(
                ticket_id=ticket_id, job_id=finding.job_id,
                kind="job_reclaim", step=None,
            )
            policy = "manual" if budget.exhausted else "retry"
            stage = self._repository.stage_expired_attempt_without_running_step
        elif disposition == "expired_attempt_with_running_step":
            step = inspection.step
            if (finding.source_step_run_id is None or finding.recovery_config is None
                    or step is None or step.key != finding.step_key):
                raise RuntimeError("Incomplete locked running-Step inspection")
            policy = "manual"
            requested_policy = finding.recovery_config.policy
            # Workflow policy and registered handler capability are independent
            # gates. Resolve by the pinned handler key, never the Step key.
            # These local lookups do not execute handlers or perform I/O.
            kind: RecoveryActionKind | None = None
            if self._handlers is not None:
                if requested_policy == "retry" and self._handlers.supports_retry(step.handler):
                    kind = "step_retry"
                elif (requested_policy == "reconcile"
                      and self._handlers.supports_reconciliation(step.handler)):
                    kind = "reconciliation"
            if kind is not None:
                budget = self._assess_locked_budget(
                    ticket_id=ticket_id, job_id=finding.job_id,
                    kind=kind, step=step,
                )
                if not budget.exhausted:
                    policy = requested_policy
            stage = self._repository.stage_expired_attempt_with_running_step
        else:
            raise RuntimeError("Unsupported recovery finalisation disposition")

        block = ExecutionBlock(
            id=uuid4(), job_id=finding.job_id, step_key=finding.step_key,
            source_step_run_id=finding.source_step_run_id,
            error=finding.error, policy=policy, created_at=now,
        )
        action = None
        if budget is not None and not budget.exhausted:
            # Validate the entire schedule before staging any writes. Use
            # the DB time from the locked inspection, not the Worker clock.
            action = RecoveryActionData(
                id=uuid4(), job_id=finding.job_id, kind=budget.kind,
                step_key=finding.step_key, execution_block_id=block.id,
                source_job_attempt_id=attempt.id,
                source_step_run_id=finding.source_step_run_id, created_at=now,
                not_before=now + timedelta(seconds=budget.delay_seconds),
            )
        result = stage(
            attempt, ticket_id=ticket_id, runs=inspection.runs,
            ended_at=now, block=block,
        )
        if action is not None:
            # The previous flush makes the block and source history visible
            # to create_action's scoped validation. Its second flush is in
            # the SAME transaction; no commit or handler execution here.
            self._actions.create_action(ticket_id=ticket_id, action=action)
        return result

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
            attempt = self._validate_history(plan.progress, plan.selected, attempts, runs)
            finding = self._classify(ticket_id, plan.version, plan.progress, plan.decisions, attempt, now)
            # Reuse the pinned Step matched by routing, without another query.
            step = (plan.decisions[attempt.job_id].step if attempt is not None
                    and finding.disposition == "expired_attempt_with_running_step" else None)
            return _RecoveryInspection(
                finding, attempt=attempt, runs=tuple(runs), now=now, step=step,
            )
        except _InconsistentExecution as exc:
            return _RecoveryInspection(self._quarantine(
                ticket_id, plan.version, "inconsistent_execution", str(exc),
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
        return _LockedRecoveryPlan(version, progress, selected, decisions)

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
        *, reclaim_job_id: UUID | None = None,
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
        if reclaim_job_id is not None and attempt is not None:
            raise _InconsistentExecution("Job reclaim cannot compete with an unfinished JobAttempt.")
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
            if reclaim_job_id is not None:
                if [job.id for job in running_jobs] != [reclaim_job_id]:
                    raise _InconsistentExecution("Job reclaim requires exactly its blocked running Job.")
                # The matched block and pending action explain this otherwise
                # invalid missing owner. Source and full Job history checks
                # remain mandatory in the separate authorisation path.
                return None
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
        # No active StepRun: use the independent Job reclaim budget, not
        # the next Step's crash replay budget. Do not reset or start it here.
        return RecoveryAssessment("expired_attempt_without_running_step", ticket_id, **details,
                                  step_key=decision.step.key)

    @staticmethod
    def _quarantine(
        ticket_id: UUID, version: int | None, code: str, message: str,
    ) -> RecoveryAssessment:
        return RecoveryAssessment("quarantine_required", ticket_id, state_version=version,
                                  error=ErrorData(code=code, message=message))
