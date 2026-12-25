"""Durable recovery scheduling and authorisation history."""

from datetime import datetime
from typing import get_args
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    column,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ...schemas.recovery import RecoveryActionKind
from ..base import Base
from ..mixins import CreatedAtMixin, UUIDMixin


class RecoveryAction(UUIDMixin, CreatedAtMixin, Base):
    """One recovery action, separate from actual execution history.

    Pending actions have neither authorised_at nor cancelled_at. Only a
    durably authorised action consumes a budget. Its target execution rows
    must be created in the authorisation transaction; the action does not
    track their eventual success or failure.

    The block ID identifies a JSONB ExecutionBlock generation, not a table.
    Recovery services must check current block identity, cross-record
    ownership, policy, evidence, limits and allowed transitions under the
    Ticket lock. CHECK constraints enforce row shape, not recovery authority.
    """

    __tablename__ = "recovery_actions"

    __table_args__ = (
        UniqueConstraint(
            "execution_block_id", name="uq_recovery_actions_execution_block_id",
        ),
        UniqueConstraint(
            "target_job_attempt_id", name="uq_recovery_actions_target_job_attempt_id",
        ),
        UniqueConstraint(
            "target_step_run_id", name="uq_recovery_actions_target_step_run_id",
        ),
        CheckConstraint(
            column("kind").in_(get_args(RecoveryActionKind)),
            name="ck_recovery_actions_kind",
        ),
        CheckConstraint(
            "step_key ~ '^[A-Za-z_][A-Za-z0-9_]*$'",
            name="ck_recovery_actions_step_key",
        ),
        CheckConstraint(
            "not_before >= created_at",
            name="ck_recovery_actions_schedule_time",
        ),
        CheckConstraint(
            "authorised_at IS NULL OR authorised_at >= not_before",
            name="ck_recovery_actions_authorisation_time",
        ),
        CheckConstraint(
            "cancelled_at IS NULL OR cancelled_at >= created_at",
            name="ck_recovery_actions_cancellation_time",
        ),
        CheckConstraint(
            "authorised_at IS NULL OR cancelled_at IS NULL",
            name="ck_recovery_actions_lifecycle",
        ),
        CheckConstraint(
            "(kind = 'job_reclaim' AND source_step_run_id IS NULL) OR "
            "(kind <> 'job_reclaim' AND source_step_run_id IS NOT NULL)",
            name="ck_recovery_actions_source_scope",
        ),
        CheckConstraint(
            "(authorised_at IS NULL AND target_job_attempt_id IS NULL "
            "AND target_step_run_id IS NULL) OR "
            "(authorised_at IS NOT NULL AND target_job_attempt_id IS NOT NULL AND "
            "((kind = 'job_reclaim' AND target_step_run_id IS NULL) OR "
            "(kind <> 'job_reclaim' AND target_step_run_id IS NOT NULL)))",
            name="ck_recovery_actions_target_scope",
        ),
        CheckConstraint(
            "target_job_attempt_id IS NULL OR source_job_attempt_id <> target_job_attempt_id",
            name="ck_recovery_actions_distinct_attempts",
        ),
        CheckConstraint(
            "target_step_run_id IS NULL OR source_step_run_id <> target_step_run_id",
            name="ck_recovery_actions_distinct_runs",
        ),
        # Supports both the Job-wide claim budget and Job/Step budgets.
        Index(
            "ix_recovery_actions_authorised_budget",
            "job_id", "kind", "step_key",
            postgresql_where=text("authorised_at IS NOT NULL"),
        ),
        # Only pending actions participate in due-work discovery.
        Index(
            "ix_recovery_actions_pending_due",
            "not_before",
            postgresql_where=text("authorised_at IS NULL AND cancelled_at IS NULL"),
        ),
        {"schema": "neatjoy"},
    )

    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.jobs.id", ondelete="RESTRICT"),
    )

    kind: Mapped[RecoveryActionKind] = mapped_column(String(30))
    step_key: Mapped[str] = mapped_column(String(100))
    execution_block_id: Mapped[UUID] = mapped_column()

    source_job_attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.job_attempts.id", ondelete="RESTRICT"),
    )
    source_step_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.step_runs.id", ondelete="RESTRICT"),
    )
    target_job_attempt_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.job_attempts.id", ondelete="RESTRICT"),
    )
    target_step_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.step_runs.id", ondelete="RESTRICT"),
    )

    # Scheduling code must supply created_at explicitly from the database
    # clock sampled after locking, rather than rely on the mixin's NOW()
    # default (transaction start time). All timestamps are timezone-aware.
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    authorised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
