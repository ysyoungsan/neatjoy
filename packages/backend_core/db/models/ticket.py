from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Ticket(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "tickets"

    __table_args__ = (
        UniqueConstraint(
            "request_key",
            name="uq_tickets_request_key",
        ),
        CheckConstraint(
            "jsonb_typeof(request_json) = 'object'",
            name="ck_tickets_request_json",
        ),
        CheckConstraint(
            "complaint_id IS NULL OR customer_property_id IS NOT NULL",
            name="ck_tickets_complaint_customer_property",
        ),
        {"schema": "neatjoy"},
    )

    ticket_type_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.ticket_types.id", ondelete="RESTRICT"),
        index=True,
    )

    customer_property_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.customer_properties.id", ondelete="RESTRICT"),
        index=True,
    )

    complaint_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.complaints.id", ondelete="RESTRICT"),
        index=True,
    )

    feedback_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.feedback.id", ondelete="RESTRICT"),
        index=True,
    )

    target_appointment_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.appointments.id", ondelete="RESTRICT"),
        index=True,
    )

    target_recurring_service_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.recurring_services.id", ondelete="RESTRICT"),
        index=True,
    )

    origin_conversation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.conversations.id", ondelete="RESTRICT"),
        index=True,
    )

    request_json: Mapped[dict] = mapped_column(JSONB)

    # Prevents duplicate Ticket creation when the same request is submitted multiple times.
    # This is known as idempotency.
    request_key: Mapped[str] = mapped_column(String(150))