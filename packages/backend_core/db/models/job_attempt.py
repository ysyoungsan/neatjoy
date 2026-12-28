from datetime import datetime
from typing import get_args
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    column,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...schemas.statuses import ExecutionStatus
from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class JobAttempt(UUIDMixin, TimestampMixin, Base):
    """
    Represents one execution attempt for a Job.

    A Job may have multiple attempts due to waiting, retries or Worker
    termination. Reconciliation runs as a separate Ticket with its own Jobs.

    Example of error_json:
    {
        "code": "lease_expired",
        "message": "Execution lease expired before completion."
    }
    """

    __tablename__ = "job_attempts"

    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "attempt_no",
            name="uq_job_attempts_job_attempt_no",
        ),
        CheckConstraint(
            "attempt_no >= 1",
            name="ck_job_attempts_attempt_no",
        ),
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_job_attempts_execution_time",
        ),
        CheckConstraint(
            column("status").in_(get_args(ExecutionStatus)),
            name="ck_job_attempts_status",
        ),
        CheckConstraint(
            "(status = 'running' AND ended_at IS NULL) OR "
            "(status <> 'running' AND ended_at IS NOT NULL)",
            name="ck_job_attempts_status_ended_at",
        ),
        CheckConstraint(
            "error_json IS NULL OR "
            "(status = 'failed' AND jsonb_typeof(error_json) = 'object')",
            name="ck_job_attempts_error_json",
        ),
        CheckConstraint(
            "recovery_json IS NULL OR "
            "(status = 'failed' AND jsonb_typeof(recovery_json) = 'object')",
            name="ck_job_attempts_recovery_json",
        ),
        {"schema": "neatjoy"},
    )

    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.jobs.id", ondelete="RESTRICT"),
    )

    attempt_no: Mapped[int] = mapped_column(Integer)

    # Running means the attempt has not ended; the lease determines ownership.
    # Failed includes abnormal termination and uncertain execution results.
    status: Mapped[ExecutionStatus] = mapped_column(String(30))

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
    )

    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )

    worker_id: Mapped[str] = mapped_column(String(150))

    lease_token: Mapped[UUID] = mapped_column()

    lease_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )

    # Diagnostics for abnormal endings; an error code alone never authorises retry.
    error_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )

    # Final recovery decision for this failed attempt. Preserve the original error.
    recovery_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )
