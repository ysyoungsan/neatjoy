"""Recovery assessment and guarded cleanup of expired normal attempts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, get_args
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import (
    ClaimedJobAttempt, FinalisedJobAttempt, JobAttemptRepository,
)
from backend_core.repositories.recovery import RecoveryRepository
from backend_core.repositories.recovery_action import RecoveryActionRepository
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryActionKind
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.state import JobProgress, StateData, StepProgress
from backend_core.schemas.statuses import ExecutionPurpose, ExecutionStatus
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from config import RecoveryBudgetConfig
from handlers.registry import HandlerRegistry
from schemas import (
    ReconciliationOwnership, RecoveryAssessment, RecoveryBudgetAssessment, RecoveryDisposition,
)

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

    state: State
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
    block. Job reclaim and Step retry authorisation establish new normal ownership
    and clear only their matched retry block atomically. A Step retry also
    replaces the selected StepRun and advances State exactly once. Reconciliation
    authorisation establishes probe-only ownership and retains the block,
    original selected StepRun and State version. Verification and renewal
    re-read that exact authorised probe ownership under the Ticket lock.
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
        self._step_runs = StepRunRepository(session)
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
        return self._authorise_recovery(
            kind="job_reclaim", ticket_id=ticket_id, action_id=action_id,
            execution_block_id=execution_block_id, job_attempt_id=job_attempt_id,
            lease_token=lease_token, worker_id=worker_id,
            expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds, step_run_id=None,
        )

    def authorise_step_retry(
        self, *, ticket_id: UUID, action_id: UUID, execution_block_id: UUID,
        job_attempt_id: UUID, step_run_id: UUID, lease_token: UUID, worker_id: str,
        expected_state_version: int, lease_duration_seconds: int,
    ) -> ClaimedJobAttempt:
        """Authorise a due retry of the exact interrupted Step.

        Recheck the pinned retry policy and explicitly declared replay-safe
        handler under the Ticket lock. That declaration is a trusted deployment
        requirement (including overlap with the expired execution), not proof
        of any particular external effect. No handler or external probe runs
        here. The execution coordinator must independently establish safe
        inputs/effect identity and live ownership before invoking a handler.

        Caller preallocates and retains both target IDs and the lease token.
        Commit all writes together, or roll back on ANY exception. Return the
        existing claim contract with the updated State and selected StepRun.
        Never execute on an unconfirmed commit or on an expired lease.
        """
        if not isinstance(step_run_id, UUID):
            raise TypeError("step_run_id must be a UUID")
        return self._authorise_recovery(
            kind="step_retry", ticket_id=ticket_id, action_id=action_id,
            execution_block_id=execution_block_id, job_attempt_id=job_attempt_id,
            step_run_id=step_run_id, lease_token=lease_token, worker_id=worker_id,
            expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds,
        )

    def authorise_reconciliation(
        self, *, ticket_id: UUID, action_id: UUID, execution_block_id: UUID,
        job_attempt_id: UUID, step_run_id: UUID, lease_token: UUID, worker_id: str,
        expected_state_version: int, lease_duration_seconds: int,
    ) -> ClaimedJobAttempt:
        """Authorise the first due reconciliation probe for a blocked Step.

        Reuse locked validation of the interrupted normal execution. Require
        the pinned reconcile policy, separate registered probe and independent
        budget. The new attempt has reconciliation purpose and its own StepRun.
        Keep the exact block and original State selection; never run the normal
        handler or infer the business result here. No evidence is published.

        Preallocate/retain both target IDs and the token before submission.
        Caller owns the transaction and must roll back on ANY error. Commit,
        then verify the authorised action, block, source and target identities,
        reconciliation lease and handler capability before invoking the probe.
        The returned claim has purpose="reconciliation" and unchanged State;
        the probe's StepRun ID is the caller's preallocated step_run_id, NOT
        the StepRun selected in State. Normal execution APIs remain forbidden.
        """
        if not isinstance(step_run_id, UUID):
            raise TypeError("step_run_id must be a UUID")
        return self._authorise_recovery(
            kind="reconciliation", ticket_id=ticket_id, action_id=action_id,
            execution_block_id=execution_block_id, job_attempt_id=job_attempt_id,
            step_run_id=step_run_id, lease_token=lease_token, worker_id=worker_id,
            expected_state_version=expected_state_version,
            lease_duration_seconds=lease_duration_seconds,
        )

    def _authorise_recovery(
        self, *, kind: RecoveryActionKind, ticket_id: UUID, action_id: UUID,
        execution_block_id: UUID, job_attempt_id: UUID, step_run_id: UUID | None,
        lease_token: UUID, worker_id: str, expected_state_version: int,
        lease_duration_seconds: int,
    ) -> ClaimedJobAttempt:
        """Shared locked authorisation; only normal recovery clears the block."""
        if kind not in get_args(RecoveryActionKind) or (step_run_id is not None) != (kind != "job_reclaim"):
            raise ValueError("Unsupported recovery authorisation scope")
        step_recovery = kind != "job_reclaim"
        reconciliation = kind == "reconciliation"
        label = {"job_reclaim": "Job reclaim", "step_retry": "Step retry",
                 "reconciliation": "Reconciliation"}[kind]
        policy = "reconcile" if reconciliation else "retry"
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
            if (block is None or block.id != execution_block_id or block.policy != policy
                    or (block.source_step_run_id is not None) != step_recovery
                    or block.error.code != "lease_expired"):
                raise ValueError(f"Execution block does not permit {label}")
            # All cooperating writers lock Ticket first. Read the action under
            # that lock; authorise_action takes its row lock after history.
            action = self._actions.get_action(ticket_id=ticket_id, action_id=action_id)
            if action is None:
                raise LookupError("RecoveryAction not found for Ticket")
            if action.kind != kind:
                raise ValueError(f"RecoveryAction is not a {label}")
            if action.authorised_at is not None or action.cancelled_at is not None:
                raise ValueError("RecoveryAction is not pending")
            self._validate_action_block_scope(block, action)

            plan, step = self._load_action_plan(ticket_id, action, expected_state_version)
            progress = plan.progress
            attempts, runs, now = self._repository.load_history(
                {job.id for job in progress.jobs}, set(plan.selected),
                full_history_job_id=action.job_id,
            )
            self._validate_history(
                progress, plan.selected, attempts, runs, blocked_job_id=action.job_id,
                interrupted_run_id=action.source_step_run_id,
            )
            source, source_run = self._validate_recovery_source(
                progress, block, action, attempts, runs, now,
                job_attempt_id=job_attempt_id, lease_token=lease_token,
                step_run_id=step_run_id,
            )
            if now < action.not_before:
                raise ValueError("RecoveryAction is not due")
            budget = self._assess_locked_budget(
                ticket_id=ticket_id, job_id=action.job_id, kind=kind, step=step if step_recovery else None,
            )
            if budget.exhausted:
                raise ValueError(f"{label} budget is exhausted")

        # Keep the block until every target record and the authorisation are
        # flushed. All writes are in the caller's SAME transaction.
        attempt_args = dict(
            source=source, progress=progress, state_version=plan.version,
            job_attempt_id=job_attempt_id, lease_token=lease_token, worker_id=worker_id,
            duration=duration, not_before=action.not_before,
        )
        if step_recovery:
            if source_run is None or step_run_id is None:
                raise RuntimeError(f"Incomplete validated {label} inspection")
            stage_attempt = (self._attempts.stage_reconciliation_attempt if reconciliation
                             else self._attempts.stage_retry_attempt)
            stage_run = (self._step_runs.stage_reconciliation_step_run if reconciliation
                         else self._step_runs.stage_retried_step_run)
            claim = stage_attempt(**attempt_args, source_step_run_id=source_run.id)
            started = stage_run(
                state=plan.state, source=source_run, claim=claim,
                step_run_id=step_run_id, started_at=claim.lease_expires_at - duration,
            )
            if not reconciliation:
                claim = replace(claim, state_version=started.state_version, state_data=started.state_data)
        else:
            claim = self._attempts.stage_reclaimed_attempt(**attempt_args)
        authorised = self._actions.authorise_action(
            ticket_id=ticket_id, action_id=action_id, execution_block_id=execution_block_id,
            target_job_attempt_id=claim.job_attempt_id, target_step_run_id=step_run_id,
        )
        if authorised != action.model_copy(update={
            "authorised_at": authorised.authorised_at, "target_job_attempt_id": claim.job_attempt_id,
            "target_step_run_id": step_run_id,
        }):
            raise ValueError(f"RecoveryAction changed during {label}")
        if (authorised.authorised_at is None
                or not claim.lease_expires_at - duration <= authorised.authorised_at < claim.lease_expires_at):
            raise ValueError(f"New {label} lease is not valid at authorisation")
        if reconciliation:
            # Authorised probe ownership is deliberately NOT normal execution
            # authority. Recheck the exact retained block, including diagnostics.
            self._blocks.verify_execution_block(ticket_id, block)
        else:
            self._blocks.clear_execution_block(ticket_id, block)
        return claim

    def _load_action_plan(
        self, ticket_id: UUID, action: RecoveryActionData, expected_state_version: int,
    ) -> tuple[_LockedRecoveryPlan, StepDefinition]:
        """Shared fresh routing/policy/capability checks for a matched action."""
        step_recovery = action.kind != "job_reclaim"
        reconciliation = action.kind == "reconciliation"
        label = {"job_reclaim": "Job reclaim", "step_retry": "Step retry",
                 "reconciliation": "Reconciliation"}[action.kind]
        policy = "reconcile" if reconciliation else "retry"
        plan = self._load_locked_plan(ticket_id)
        if isinstance(plan, RecoveryAssessment):
            raise ValueError(f"{label} is not permitted: {plan.disposition}")
        if plan.version != expected_state_version:
            raise ValueError("State version mismatch")
        progress = plan.progress
        if progress.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")
        decision = plan.decisions.get(action.job_id)
        if (decision is None or decision.status != ("recovery_required" if step_recovery else "ready")
                or decision.step is None or decision.step.key != action.step_key):
            raise ValueError(f"{label} does not match the eligible {'interrupted' if step_recovery else 'idle'} Step")
        step = decision.step
        if step_recovery:
            selected = plan.selected.get(action.source_step_run_id)
            if (selected is None or selected[0] != action.job_id
                    or selected[1].key != step.key or selected[1].status != "running"):
                raise ValueError(f"{label} source does not match the selected running Step")
            if step.get_recovery_config().policy != policy:
                raise ValueError(f"Pinned recovery policy does not permit {label}")
            if reconciliation:
                if self._handlers is None or not self._handlers.supports_reconciliation(step.handler):
                    raise ValueError("Reconciliation requires a registered reconciliation handler")
            elif self._handlers is None or not self._handlers.supports_retry(step.handler):
                raise ValueError("Step retry requires a registered retry-safe handler")
        return plan, step

    @staticmethod
    def _validate_action_block_scope(block: ExecutionBlock, action: RecoveryActionData) -> None:
        if (action.execution_block_id != block.id or action.job_id != block.job_id
                or action.step_key != block.step_key
                or action.source_step_run_id != block.source_step_run_id
                or action.created_at < block.created_at):
            raise ValueError("RecoveryAction does not match execution block")

    def verify_reconciliation_ownership(
        self, *, ticket_id: UUID, job_id: UUID, action_id: UUID,
        execution_block_id: UUID, job_attempt_id: UUID, step_run_id: UUID,
        lease_token: UUID, expected_state_version: int,
    ) -> ReconciliationOwnership:
        """Verify the exact committed probe in a fresh caller-owned transaction.

        This is a read-only observation. Use only after claim commit (or to
        investigate an ambiguous commit using retained IDs and token). The
        block, authorised action, pinned policy/handler and full execution
        lineage must still agree, and the lease must be live. It is not proof
        of a business effect, nor permission to start a normal Step. Never
        invoke a handler while holding these locks. Later guarded operations
        must repeat verification in their own transaction.
        """
        ownership, _, _ = self._inspect_reconciliation_ownership(
            ticket_id=ticket_id, job_id=job_id, action_id=action_id,
            execution_block_id=execution_block_id, job_attempt_id=job_attempt_id,
            step_run_id=step_run_id, lease_token=lease_token,
            expected_state_version=expected_state_version,
        )
        return ownership

    def renew_reconciliation_lease(
        self, *, ticket_id: UUID, job_id: UUID, action_id: UUID,
        execution_block_id: UUID, job_attempt_id: UUID, step_run_id: UUID,
        lease_token: UUID, expected_state_version: int, lease_duration_seconds: int,
    ) -> datetime:
        """Renew the already authorised probe, never normal execution ownership.

        Repeat the same locked inspection as verification. Authorisation
        already consumed the budget; a heartbeat neither counts nor spends
        another action, even if budget configuration has changed. Only the
        target Attempt expiry may change. Caller owns the short transaction;
        commit before relying on the returned expiry, roll back on any error.
        """
        if type(lease_duration_seconds) is not int or lease_duration_seconds < 1:
            raise ValueError("lease_duration_seconds must be a positive integer")
        duration = timedelta(seconds=lease_duration_seconds)
        _, attempt, now = self._inspect_reconciliation_ownership(
            ticket_id=ticket_id, job_id=job_id, action_id=action_id,
            execution_block_id=execution_block_id, job_attempt_id=job_attempt_id,
            step_run_id=step_run_id, lease_token=lease_token,
            expected_state_version=expected_state_version,
        )
        return self._attempts.stage_reconciliation_lease_renewal(
            attempt=attempt, lease_token=lease_token, inspected_at=now, duration=duration,
        )

    def _inspect_reconciliation_ownership(
        self, *, ticket_id: UUID, job_id: UUID, action_id: UUID,
        execution_block_id: UUID, job_attempt_id: UUID, step_run_id: UUID,
        lease_token: UUID, expected_state_version: int,
    ) -> tuple[ReconciliationOwnership, JobAttempt, datetime]:
        session = self._session
        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")
        for name, value in (
            ("ticket_id", ticket_id), ("job_id", job_id), ("action_id", action_id),
            ("execution_block_id", execution_block_id), ("job_attempt_id", job_attempt_id),
            ("step_run_id", step_run_id), ("lease_token", lease_token),
        ):
            if not isinstance(value, UUID):
                raise TypeError(f"{name} must be a UUID")
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("expected_state_version must be a positive integer")
        if session.new or session.dirty or session.deleted:
            raise RuntimeError("A clean Session is required for reconciliation ownership")

        with session.no_autoflush:
            block = self._blocks.get_execution_block(ticket_id, for_update=True)
            if (block is None or block.id != execution_block_id or block.job_id != job_id
                    or block.policy != "reconcile" or block.error.code != "lease_expired"):
                raise ValueError("Execution block does not permit reconciliation ownership")
            # Refuse noncanonical persisted blocks, as at authorisation. This
            # second read retains the same Ticket lock, before State/history.
            self._blocks.verify_execution_block(ticket_id, block)
            action = self._actions.get_action(ticket_id=ticket_id, action_id=action_id)
            if action is None:
                raise LookupError("RecoveryAction not found for Ticket")
            if (action.id != action_id or action.kind != "reconciliation"
                    or action.authorised_at is None or action.cancelled_at is not None):
                raise ValueError("RecoveryAction is not an authorised reconciliation")
            self._validate_action_block_scope(block, action)
            if (action.target_job_attempt_id != job_attempt_id
                    or action.target_step_run_id != step_run_id):
                raise ValueError("Reconciliation target execution IDs do not match RecoveryAction")

            plan, step = self._load_action_plan(ticket_id, action, expected_state_version)
            attempts, runs, now = self._repository.load_history(
                {job.id for job in plan.progress.jobs}, set(plan.selected),
                full_history_job_id=action.job_id,
            )
            targets = [attempt for attempt in attempts if attempt.id == job_attempt_id]
            if len(targets) != 1 or targets[0].job_id != action.job_id:
                raise ValueError("Reconciliation JobAttempt ownership mismatch")
            attempt = targets[0]
            self._attempts.validate_lease_owner(attempt, lease_token=lease_token, purpose="reconciliation")
            expiry = self._attempts.require_live_lease(attempt, now)
            if (attempt.error_json is not None or type(attempt.attempt_no) is not int
                    or not action.not_before <= attempt.started_at <= action.authorised_at <= now):
                raise ValueError("Invalid reconciliation JobAttempt lifecycle")
            target_runs = [run for run in runs if run.job_attempt_id == attempt.id]
            if len(target_runs) != 1:
                raise ValueError("Reconciliation JobAttempt requires exactly one probe StepRun")
            probe = target_runs[0]
            if (probe.id != step_run_id or probe.id in plan.selected
                    or probe.step_key != step.key or probe.operation_key != f"{job_id}:{step.key}"
                    or probe.status != "running" or probe.ended_at is not None
                    or probe.outcome is not None or probe.error_json is not None
                    or probe.started_at != attempt.started_at):
                raise ValueError("Invalid reconciliation StepRun ownership or lifecycle")

            # The exact verified pair is the only exception to the ordinary
            # blocked-history rule. Validate the remaining history just as at
            # initial authorisation; all other unfinished executions still
            # fail closed. Do not discard any unrelated run/attempt.
            prior_attempts = [item for item in attempts if item is not attempt]
            prior_runs = [item for item in runs if item is not probe]
            self._validate_history(
                plan.progress, plan.selected, prior_attempts, prior_runs,
                blocked_job_id=action.job_id, interrupted_run_id=action.source_step_run_id,
            )
            source, source_run = self._validate_recovery_source(
                plan.progress, block, action, prior_attempts, prior_runs, now,
                job_attempt_id=job_attempt_id, lease_token=lease_token, step_run_id=step_run_id,
            )
            if (source_run is None or probe.operation_key != source_run.operation_key
                    or attempt.attempt_no != source.attempt_no + 1
                    or attempt.started_at < source.ended_at):
                raise ValueError("Reconciliation target does not follow its source execution")

            ownership = ReconciliationOwnership(
                action=action, block=block, step=step, operation_key=probe.operation_key,
                state_version=plan.version, state_data=plan.progress, lease_expires_at=expiry,
            )
            return ownership, attempt, now

    @staticmethod
    def _validate_recovery_source(
        progress: StateData, block: ExecutionBlock, action: RecoveryActionData,
        attempts: list[JobAttempt], runs: list[StepRun], now: datetime,
        *, job_attempt_id: UUID, lease_token: UUID, step_run_id: UUID | None,
    ) -> tuple[JobAttempt, StepRun | None]:
        """Check the latest expired normal attempt and full blocked Job history.

        For reconciliation this is the initial probe for this interruption.
        Ended reconciliation probes require a new verified block/action
        generation in a later resolution stage, not reuse of this transition.
        """
        step_recovery = action.kind != "job_reclaim"
        label = {"job_reclaim": "Job reclaim", "step_retry": "Step retry",
                 "reconciliation": "Reconciliation"}[action.kind]
        if any(attempt.id == job_attempt_id or attempt.lease_token == lease_token
               for attempt in attempts):
            raise ValueError(f"{label} requires a fresh attempt ID and lease token")
        if step_run_id is not None and any(run.id == step_run_id for run in runs):
            raise ValueError(f"{label} requires a fresh StepRun ID")
        history = [attempt for attempt in attempts if attempt.job_id == action.job_id]
        source = next((attempt for attempt in history if attempt.id == action.source_job_attempt_id), None)
        if source is None:
            raise ValueError("Source JobAttempt does not belong to the Job")
        numbers = [attempt.attempt_no for attempt in history]
        if (any(type(number) is not int or number < 1 for number in numbers)
                or len(numbers) != len(set(numbers)) or source.attempt_no != max(numbers)
                or source.attempt_no >= 2_147_483_647):
            raise ValueError(f"{label} requires a valid latest source JobAttempt")
        if (source.purpose != "execution" or source.status != "failed"
                or source.ended_at != block.created_at or source.lease_expires_at is None
                or not source.started_at <= source.lease_expires_at <= source.ended_at <= now
                or source.error_json != block.error.model_dump(mode="json")):
            raise ValueError(f"Source JobAttempt does not match the expired {'Step' if step_recovery else 'boundary'} block")
        ordered = sorted(history, key=lambda attempt: attempt.attempt_no)
        if any(attempt.ended_at is None or not attempt.started_at <= attempt.ended_at <= now
               for attempt in ordered) or any(
                   before.ended_at > after.started_at for before, after in zip(ordered, ordered[1:])
               ):
            raise ValueError(f"{label} attempt history times are inconsistent")
        owners = {attempt.id: attempt for attempt in history}
        job = next(item for item in progress.jobs if item.id == action.job_id)
        steps = {step.key: step for step in job.steps}
        source_run = None
        for run in runs:
            owner = owners.get(run.job_attempt_id)
            if owner is None:
                continue
            step = steps.get(run.step_key)
            # Neither recovery route can make a previously executed idle or
            # skipped Step into untouched work. Inspect unselected history too.
            if (step is None or step.status not in ("completed", "running")
                    or (step.status == "running" and not step_recovery) or run.ended_at is None
                    or not owner.started_at <= run.started_at <= run.ended_at <= owner.ended_at
                    or run.operation_key != f"{action.job_id}:{run.step_key}"):
                raise ValueError(f"{label} has inconsistent historical StepRun lineage")
            if step_recovery and run.id == action.source_step_run_id:
                if (source_run is not None or owner.id != source.id or run.step_key != action.step_key
                        or step.status != "running" or step.step_run_id != run.id
                        or run.status != "failed" or run.outcome is not None
                        or run.ended_at != source.ended_at or run.started_at >= source.lease_expires_at
                        or run.error_json != block.error.model_dump(mode="json")):
                    raise ValueError("Source StepRun does not match the expired Step block")
                source_run = run
            elif step.status == "running":
                # Earlier failed/yielded executions may precede the latest
                # interrupted retry. A completed result or another run on
                # the source attempt is not a valid interrupted history.
                if owner.id == source.id or owner.purpose != "execution" or run.status not in ("failed", "yielded"):
                    raise ValueError(f"{label} has conflicting history for the interrupted Step")
            elif owner.id == source.id:
                if run.status != "completed" or run.id != step.step_run_id or run.error_json is not None:
                    raise ValueError("Source JobAttempt has non-completed or unselected StepRun history")
        if step_recovery:
            if source_run is None:
                raise ValueError("Source StepRun does not belong to the expired Step block")
            # The completed selected prefix must precede this interrupted
            # execution. A later saved result is not a safe retry boundary.
            completed_ids = {step.step_run_id for step in job.steps if step.status == "completed"}
            if any(run.id in completed_ids and run.ended_at > source_run.started_at for run in runs):
                raise ValueError(f"{label} completed prefix overlaps the interrupted Step")
        return source, source_run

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
        return _LockedRecoveryPlan(state, version, progress, selected, decisions)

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
        *, blocked_job_id: UUID | None = None, interrupted_run_id: UUID | None = None,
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
        if blocked_job_id is not None and attempt is not None:
            raise _InconsistentExecution("Recovery cannot compete with an unfinished JobAttempt.")
        if attempt is not None:
            if attempt.purpose != "execution":
                raise _InconsistentExecution("Reconciliation attempt has no execution block.")
            if attempt.lease_expires_at is None:
                raise _InconsistentExecution("Running JobAttempt has no lease expiry.")

        runs_by_id = {run.id: run for run in runs}
        for run_id, (job_id, step) in selected.items():
            run = runs_by_id.get(run_id)
            owner = attempts_by_id.get(run.job_attempt_id) if run is not None else None
            # The exact blocked interrupted Step is the only permitted
            # discrepancy between logical running progress and failed history.
            expected_status = (
                "failed" if blocked_job_id == job_id and interrupted_run_id == run_id
                and step.status == "running" else _RUN_STATUS[step.status]
            )
            if (run is None or owner is None or owner.job_id != job_id or run.step_key != step.key
                    or run.status != expected_status or run.outcome != step.outcome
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
            if blocked_job_id is not None:
                if [job.id for job in running_jobs] != [blocked_job_id]:
                    raise _InconsistentExecution("Recovery requires exactly its blocked running Job.")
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
