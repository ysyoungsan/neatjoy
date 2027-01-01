from datetime import datetime
from typing import get_args
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    column,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ...schemas.statuses import ApprovalStatus
from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Approval(UUIDMixin, TimestampMixin, Base):
    """
    Represents a request for a customer or owner decision.

    Example records
    id	ticket_id	target_type	target_id	decision_maker	decision
    AP1	T1	        Quote	    Q1	        customer	    pending
    AP2	T2	        Quote	    Q2	        customer	    approved
    AP3	T3	        Quote	    Q3	        owner	        declined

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
        CheckConstraint(
            column("decision").in_(get_args(ApprovalStatus)),
            name="ck_approvals_decision",
        ),
        CheckConstraint(
            "(decision = 'pending' AND decided_at IS NULL) OR "
            "(decision <> 'pending' AND decided_at IS NOT NULL)",
            name="ck_approvals_decision_decided_at",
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

    decision: Mapped[ApprovalStatus] = mapped_column(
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
