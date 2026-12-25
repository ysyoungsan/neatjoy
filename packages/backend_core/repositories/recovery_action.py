"""Persistence for durable recovery schedules and authorised-action history."""

from typing import Annotated, get_args
from uuid import UUID

from pydantic import ConfigDict, Field, TypeAdapter
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.recovery_action import RecoveryAction
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryActionKind
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.workflow import Key

from .execution_block import ExecutionBlockRepository


_STEP_KEY = TypeAdapter(Annotated[Key, Field(max_length=100)], config=ConfigDict(strict=True))


class RecoveryActionRepository:
    """Store recovery facts; never decide whether a handler may run.

    All operations require a caller-owned transaction. Writes acquire the
    Ticket lock before any RecoveryAction row lock. Coordinators must acquire
    that same Ticket lock before inspecting State, execution history, budgets
    or effect evidence, and retain it through commit. Read-only discovery is
    not authority. Only trusted internal recovery code may call mutations.

    The caller must verify the pinned Workflow, ownership, execution lineage,
    safety, limits and recovery policy in that transaction. Before creating an
    action, flush its block and source records; before authorising it, flush
    the newly created target execution rows, but do not commit or clear the
    block. Queries do not implicitly flush pending changes. Do not pass or
    query unflushed edits to the action rows themselves. Roll back the entire
    transaction on error. No method starts execution or commits.
    """

    def __init__(self, session: Session):
        self._session = session
        self._blocks = ExecutionBlockRepository(session)

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    @staticmethod
    def _require_uuid(name: str, value: UUID) -> None:
        if not isinstance(value, UUID):
            raise TypeError(f"{name} must be a UUID")

    def _lock_ticket(self, ticket_id: UUID) -> None:
        if self._session.scalar(
            select(Ticket.id).where(Ticket.id == ticket_id).with_for_update()
        ) is None:
            raise LookupError("Ticket not found")

    def _load_action(
        self, ticket_id: UUID, predicate: ColumnElement[bool], *, for_update: bool,
    ) -> RecoveryAction | None:
        query = (
            select(RecoveryAction)
            .join(Job, Job.id == RecoveryAction.job_id)
            .where(Job.ticket_id == ticket_id, predicate)
            .execution_options(populate_existing=True)
        )
        if for_update:
            query = query.with_for_update(of=RecoveryAction)
        return self._session.scalar(query)

    @staticmethod
    def _snapshot(action: RecoveryAction) -> RecoveryActionData:
        return RecoveryActionData.model_validate(action, from_attributes=True)

    def _get_action(
        self, ticket_id: UUID, predicate: ColumnElement[bool], *, for_update: bool,
    ) -> RecoveryActionData | None:
        with self._session.no_autoflush:
            if for_update:
                self._lock_ticket(ticket_id)
            action = self._load_action(ticket_id, predicate, for_update=for_update)
            return self._snapshot(action) if action is not None else None

    def get_action(
        self, *, ticket_id: UUID, action_id: UUID, for_update: bool = False,
    ) -> RecoveryActionData | None:
        """Read a validated snapshot scoped to a Ticket, optionally locking it."""
        self._require_transaction()
        self._require_uuid("ticket_id", ticket_id)
        self._require_uuid("action_id", action_id)
        return self._get_action(ticket_id, RecoveryAction.id == action_id, for_update=for_update)

    def get_action_by_block(
        self, *, ticket_id: UUID, execution_block_id: UUID, for_update: bool = False,
    ) -> RecoveryActionData | None:
        """Find the one action for a block generation, including ended actions."""
        self._require_transaction()
        self._require_uuid("ticket_id", ticket_id)
        self._require_uuid("execution_block_id", execution_block_id)
        return self._get_action(
            ticket_id, RecoveryAction.execution_block_id == execution_block_id,
            for_update=for_update,
        )

    @staticmethod
    def _require_pending(action: RecoveryActionData) -> None:
        if action.authorised_at is not None or action.cancelled_at is not None:
            raise ValueError("RecoveryAction is not pending")

    @staticmethod
    def _validate_block_scope(
        block: ExecutionBlock | None, action: RecoveryActionData,
    ) -> None:
        if block is None or block.id != action.execution_block_id:
            raise ValueError("RecoveryAction execution block has changed")
        if (block.job_id != action.job_id or block.step_key != action.step_key
                or block.source_step_run_id != action.source_step_run_id):
            raise ValueError("RecoveryAction does not match execution block scope")
        # This only matches the resolution route of the persisted block, not
        # the pinned handler policy, an available budget or effect safety.
        expected_policy = "reconcile" if action.kind == "reconciliation" else "retry"
        if block.policy != expected_policy:
            raise ValueError("RecoveryAction kind does not match execution block policy")
        if action.created_at < block.created_at:
            raise ValueError("RecoveryAction cannot precede its execution block")

    def _verify_execution_reference(
        self, *, ticket_id: UUID, job_id: UUID, job_attempt_id: UUID,
        step_run_id: UUID | None, step_key: str, label: str,
    ) -> None:
        # Ownership and identity are immutable. The coordinator retains the
        # relevant execution locks; this projection does not lock or edit them.
        query = (
            select(JobAttempt.id)
            .join(Job, Job.id == JobAttempt.job_id)
            .where(Job.ticket_id == ticket_id, JobAttempt.job_id == job_id,
                   JobAttempt.id == job_attempt_id)
        )
        if step_run_id is not None:
            query = query.join(StepRun, StepRun.job_attempt_id == JobAttempt.id).where(
                StepRun.id == step_run_id, StepRun.step_key == step_key,
            )
        if self._session.scalar(query) is None:
            raise ValueError(f"RecoveryAction {label} execution reference does not match Ticket, Job or Step")

    def create_action(self, *, ticket_id: UUID, action: RecoveryActionData) -> RecoveryActionData:
        """Insert a pending schedule with a caller-allocated stable ID.

        The caller supplies created_at sampled from the database clock after
        locking, and calculates not_before from the applicable delay. A block
        can have only one action, even after authorisation or cancellation.
        Duplicate insertion is rejected, not treated as a new retry: discover
        the existing action by block/ID when investigating ambiguous commits.
        """
        self._require_transaction()
        self._require_uuid("ticket_id", ticket_id)
        if not isinstance(action, RecoveryActionData):
            raise TypeError("action must be RecoveryActionData")
        validated = RecoveryActionData.model_validate(action)
        self._require_pending(validated)
        with self._session.no_autoflush:
            block = self._blocks.get_execution_block(ticket_id, for_update=True)
            self._validate_block_scope(block, validated)
            if self._load_action(ticket_id, RecoveryAction.execution_block_id == validated.execution_block_id,
                                 for_update=True) is not None:
                raise ValueError("RecoveryAction already exists for execution block")
            self._verify_execution_reference(
                ticket_id=ticket_id, job_id=validated.job_id,
                job_attempt_id=validated.source_job_attempt_id,
                step_run_id=validated.source_step_run_id, step_key=validated.step_key, label="source",
            )
        self._session.add(RecoveryAction(**validated.model_dump(mode="python")))
        self._session.flush()
        return validated

    def count_authorised_actions(
        self, *, ticket_id: UUID, job_id: UUID, kind: RecoveryActionKind,
        step_key: str | None = None,
    ) -> int:
        """Count only authorised actions; never normal Attempts or probes of due work.

        Job reclaim is Job-wide, so step_key must be omitted. The other two
        kinds require a Step key. For a budget decision, the caller must hold
        the Ticket lock continuously through the later authorisation commit.
        Missing/wrong-Ticket Jobs raise instead of producing a fresh budget.
        """
        self._require_transaction()
        self._require_uuid("ticket_id", ticket_id)
        self._require_uuid("job_id", job_id)
        if kind not in get_args(RecoveryActionKind):
            raise ValueError("Invalid RecoveryAction kind")
        conditions = [RecoveryAction.job_id == Job.id, RecoveryAction.kind == kind,
                      RecoveryAction.authorised_at.is_not(None)]
        if kind == "job_reclaim":
            if step_key is not None:
                raise ValueError("Job reclaim budget is Job-wide; omit step_key")
        else:
            key = _STEP_KEY.validate_python(step_key)
            conditions.append(RecoveryAction.step_key == key)
        # Keep the authorised predicate in the JOIN, so an existing Job with
        # no authorised actions yields zero but a missing Job yields no row.
        query = (
            select(func.count(RecoveryAction.id)).select_from(Job)
            .outerjoin(RecoveryAction, and_(*conditions))
            .where(Job.ticket_id == ticket_id, Job.id == job_id).group_by(Job.id)
        )
        with self._session.no_autoflush:
            count = self._session.scalar(query)
        if count is None:
            raise LookupError("Job not found for Ticket")
        return count

    def find_due_actions(self, *, limit: int = 100) -> list[tuple[UUID, UUID]]:
        """Return (ticket_id, action_id) candidates, not claims or authority.

        Use a stable database time for the discovery statement and the pending
        partial index. Discovery may return stale/blocked candidates: the
        coordinator must reacquire the Ticket lock and recheck everything.
        """
        self._require_transaction()
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        query = (
            select(Job.ticket_id, RecoveryAction.id)
            .join(Job, Job.id == RecoveryAction.job_id)
            .where(RecoveryAction.authorised_at.is_(None),
                   RecoveryAction.cancelled_at.is_(None),
                   RecoveryAction.not_before <= func.statement_timestamp())
            .order_by(RecoveryAction.not_before, RecoveryAction.id).limit(limit)
        )
        with self._session.no_autoflush:
            return [(ticket_id, action_id) for ticket_id, action_id in self._session.execute(query).all()]

    def _require_action(self, ticket_id: UUID, action_id: UUID) -> tuple[RecoveryAction, RecoveryActionData]:
        action = self._load_action(ticket_id, RecoveryAction.id == action_id, for_update=True)
        if action is None:
            raise LookupError("RecoveryAction not found for Ticket")
        current = self._snapshot(action)
        self._require_pending(current)
        return action, current

    def authorise_action(
        self, *, ticket_id: UUID, action_id: UUID, execution_block_id: UUID,
        target_job_attempt_id: UUID, target_step_run_id: UUID | None = None,
    ) -> RecoveryActionData:
        """Persist a service-authorised transition and consume its budget on commit.

        The target records MUST have been flushed in this same transaction by
        the coordinator after all safety and budget checks. The block must
        still be present; resolve it only after recording authorisation (or
        keep it for reconciliation). This method checks pending state, block
        generation/scope, target ownership and due time; it does not authorise
        recovery in the business sense or create execution ownership itself.
        """
        self._require_transaction()
        for name, value in (("ticket_id", ticket_id), ("action_id", action_id),
                            ("execution_block_id", execution_block_id),
                            ("target_job_attempt_id", target_job_attempt_id)):
            self._require_uuid(name, value)
        if target_step_run_id is not None:
            self._require_uuid("target_step_run_id", target_step_run_id)
        with self._session.no_autoflush:
            block = self._blocks.get_execution_block(ticket_id, for_update=True)
            action, current = self._require_action(ticket_id, action_id)
            if current.execution_block_id != execution_block_id:
                raise ValueError("RecoveryAction execution block has changed")
            self._validate_block_scope(block, current)
            self._verify_execution_reference(
                ticket_id=ticket_id, job_id=current.job_id,
                job_attempt_id=target_job_attempt_id, step_run_id=target_step_run_id,
                step_key=current.step_key, label="target",
            )
            # Database time after acquiring both locks, not the discovery
            # time or the caller's clock. Reuse the schema lifecycle checks.
            now = self._session.scalar(select(func.clock_timestamp()))
            updated = RecoveryActionData.model_validate({
                **current.model_dump(mode="python"), "authorised_at": now,
                "target_job_attempt_id": target_job_attempt_id, "target_step_run_id": target_step_run_id,
            })
        action.authorised_at = updated.authorised_at
        action.target_job_attempt_id = updated.target_job_attempt_id
        action.target_step_run_id = updated.target_step_run_id
        self._session.flush()
        return updated

    def cancel_action(self, *, ticket_id: UUID, action_id: UUID) -> RecoveryActionData:
        """Cancel a pending action without consuming its budget or changing its block.

        A stale action must be cancellable even when the original block has
        gone or is malformed. The coordinator decides when cancellation is
        appropriate; terminal actions cannot be rewritten or reactivated.
        """
        self._require_transaction()
        self._require_uuid("ticket_id", ticket_id)
        self._require_uuid("action_id", action_id)
        with self._session.no_autoflush:
            self._lock_ticket(ticket_id)
            action, current = self._require_action(ticket_id, action_id)
            now = self._session.scalar(select(func.clock_timestamp()))
            updated = RecoveryActionData.model_validate({
                **current.model_dump(mode="python"), "cancelled_at": now,
            })
        action.cancelled_at = updated.cancelled_at
        self._session.flush()
        return updated
