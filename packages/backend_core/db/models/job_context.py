from uuid import UUID

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class JobContext(UUIDMixin, TimestampMixin, Base):
    """
    Represents a preserved selection of context for a Job.

    All JobAttempts of the same Job reuse its JobContext.

    IMPORTANT:
    ContextItem versions are pinned through JobContextItem.
    """

    __tablename__ = "job_contexts"

    __table_args__ = (
        UniqueConstraint(
            "job_id",
            name="uq_job_contexts_job_id",
        ),
        {"schema": "neatjoy"},
    )

    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.jobs.id", ondelete="RESTRICT"),
    )