from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class StepRun(UUIDMixin, TimestampMixin, Base):
    """
    Represents one actual execution of a Workflow Step.

    Each retry or continuation creates a new StepRun.

    Example of error_json:
    {
        "code": "API_TIMEOUT",
        "message": "External API request timed out",
        "retryable": true
    }
    """

    __tablename__ = "step_runs"

    __table_args__ = (
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_step_runs_execution_time",
        ),
        CheckConstraint(
            "input_state_version >= 1",
            name="ck_step_runs_input_state_version",
        ),
        {"schema": "neatjoy"},
    )

    job_attempt_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.job_attempts.id", ondelete="RESTRICT"),
        index=True,
    )

    step_key: Mapped[str] = mapped_column(String(100))

    status: Mapped[str] = mapped_column(String(30))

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

    error_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )