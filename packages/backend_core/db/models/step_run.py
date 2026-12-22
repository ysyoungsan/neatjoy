from datetime import datetime
from typing import get_args
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    column,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...schemas.statuses import ExecutionStatus
from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class StepRun(UUIDMixin, TimestampMixin, Base):
    """
    Represents one actual execution of a Workflow Step.

    Each retry or continuation creates a new StepRun.

    Example of error_json:
    {
        "code": "external_result_unknown",
        "message": "External API request timed out; result is unknown."
    }
    """

    __tablename__ = "step_runs"

    __table_args__ = (
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_step_runs_execution_time",
        ),
        CheckConstraint(
            column("status").in_(get_args(ExecutionStatus)),
            name="ck_step_runs_status",
        ),
        CheckConstraint(
            "(status = 'running' AND ended_at IS NULL) OR "
            "(status <> 'running' AND ended_at IS NOT NULL)",
            name="ck_step_runs_status_ended_at",
        ),
        CheckConstraint(
            "error_json IS NULL OR "
            "(status = 'failed' AND jsonb_typeof(error_json) = 'object')",
            name="ck_step_runs_error_json",
        ),
        CheckConstraint(
            "outcome IS NULL OR status = 'completed'",
            name="ck_step_runs_outcome",
        ),
        {"schema": "neatjoy"},
    )

    job_attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.job_attempts.id", ondelete="RESTRICT"),
        index=True,
    )

    step_key: Mapped[str] = mapped_column(String(100))

    # Failed describes the execution, not necessarily the external operation.
    status: Mapped[ExecutionStatus] = mapped_column(String(30))

    outcome: Mapped[str | None] = mapped_column(String(100))

    operation_key: Mapped[str] = mapped_column(
        String(150),
        index=True,
    )

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )

    # Diagnostics for abnormal endings; an error code alone never authorises retry.
    error_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )
