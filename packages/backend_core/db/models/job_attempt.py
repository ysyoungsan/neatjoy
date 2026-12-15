from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class JobAttempt(UUIDMixin, TimestampMixin, Base):
    """
    Represents one execution or continuation of a Job.

    A Job may have multiple attempts due to waiting,
    retries or interruptions.

    Example of error_json:
    {
        "code": "PROVIDER_TIMEOUT",
        "message": "External API request timed out",
        "retryable": true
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
            "start_state_version >= 1",
            name="ck_job_attempts_start_state_version",
        ),
        CheckConstraint(
            """
            end_state_version IS NULL
            OR end_state_version >= start_state_version
            """,
            name="ck_job_attempts_end_state_version",
        ),
        {"schema": "neatjoy"},
    )

    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.jobs.id", ondelete="RESTRICT"),
    )

    attempt_no: Mapped[int] = mapped_column(Integer)

    # Status    Meaning
    # running	Currently executing
    # yielded	Stopped normally to wait for an external condition
    # completed	Successfully finished
    # failed	Execution encountered an error
    # interrupted	Execution unexpectedly stopped
    status: Mapped[str] = mapped_column(String(30))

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

    error_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )