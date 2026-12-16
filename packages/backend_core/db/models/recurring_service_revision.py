from datetime import date
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class RecurringServiceRevision(UUIDMixin, TimestampMixin, Base):
    """
    Represents an effective-dated configuration of a
    RecurringService.

    Example of schedule_json:
    {
        "frequency": "fortnightly",
        "day_of_week": "thursday",
        "local_time": "10:00",
        "timezone": "Australia/Sydney"
    }

    Example of scope_json:
    {
        "service": "bathroom_cleaning",
        "bathroom_count": 2,
        "estimated_duration_minutes": 120
    }

    IMPORTANT:
    - effective_from is inclusive.
    - effective_to is exclusive.
    - Configuration changes require a new revision.
    - Historical Appointments retain their applicable revision.
    - Changing the selected payment method creates a new revision.
    """

    __tablename__ = "recurring_service_revisions"

    __table_args__ = (
        UniqueConstraint(
            "id",
            "recurring_service_id",            
            name="uq_recurring_service_revisions_service_id",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to > effective_from",
            name="ck_recurring_service_revisions_effective_dates",
        ),
        CheckConstraint(
            "jsonb_typeof(schedule_json) = 'object'",
            name="ck_recurring_service_revisions_schedule_json",
        ),
        CheckConstraint(
            "jsonb_typeof(scope_json) = 'object'",
            name="ck_recurring_service_revisions_scope_json",
        ),
        {"schema": "neatjoy"},
    )

    recurring_service_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "neatjoy.recurring_services.id",
            ondelete="RESTRICT",
        ),
    )

    created_by_ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
        index=True,
    )

    quote_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.quotes.id", ondelete="RESTRICT"),
        index=True,
    )

    payment_method_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.payment_methods.id", ondelete="RESTRICT"),
        index=True,
    )

    effective_from: Mapped[date] = mapped_column(Date)

    effective_to: Mapped[date | None] = mapped_column(Date)

    schedule_json: Mapped[dict] = mapped_column(JSONB)

    scope_json: Mapped[dict] = mapped_column(JSONB)