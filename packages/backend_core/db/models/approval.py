from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Approval(UUIDMixin, TimestampMixin, Base):
    """
    Represents a request for a customer or owner decision.

    Example records
    id	ticket_id	target_type	target_id	decision_maker	decision
    AP1	T1	        Quote	    Q1	        customer	    pending
    AP2	T2	        Quote	    Q2	        customer	    approved
    AP3	T3	        Quote	    Q3	        owner	        rejected

    IMPORTANT:
    Worker creates the Approval.
    Flask records the authorised decision.
    Worker resumes execution based on the recorded decision.
    """

    __tablename__ = "approvals"

    __table_args__ = (
        CheckConstraint(
            "decided_at IS NULL OR decided_at >= requested_at",
            name="ck_approvals_decided_at",
        ),
        CheckConstraint(
            "expires_at IS NULL OR expires_at > requested_at",
            name="ck_approvals_expires_at",
        ),
        {"schema": "neatjoy"},
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
        index=True,
    )

    requested_by_step_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.step_runs.id", ondelete="RESTRICT"),
        index=True,
    )

    target_type: Mapped[str] = mapped_column(String(50))

    target_id: Mapped[UUID] = mapped_column()

    decision_maker: Mapped[str] = mapped_column(String(50))

    decision: Mapped[str] = mapped_column(
        String(30),
        server_default=text("'pending'"),
    )

    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
    )

    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )

    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )