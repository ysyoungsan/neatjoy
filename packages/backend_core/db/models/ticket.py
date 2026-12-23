from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    String,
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
            "execution_block IS NULL OR "
            "jsonb_typeof(execution_block) = 'object'",
            name="ck_tickets_execution_block",
        ),
        CheckConstraint(
            "complaint_id IS NULL OR customer_property_id IS NOT NULL",
            name="ck_tickets_complaint_customer_property",
        ),
        ForeignKeyConstraint(
            ["complaint_id", "customer_property_id"],
            [
                "neatjoy.complaints.id",
                "neatjoy.complaints.customer_property_id",
            ],
            name="fk_tickets_complaint_customer_property",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        CheckConstraint(
            "feedback_id IS NULL OR customer_property_id IS NOT NULL",
            name="ck_tickets_feedback_customer_property",
        ),
        ForeignKeyConstraint(
            ["feedback_id", "customer_property_id"],
            [
                "neatjoy.feedback.id",
                "neatjoy.feedback.customer_property_id",
            ],
            name="fk_tickets_feedback_customer_property",
            ondelete="RESTRICT",
            use_alter=True,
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
        index=True,
    )

    feedback_id: Mapped[UUID | None] = mapped_column(
        index=True,
    )

    target_appointment_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.appointments.id",
            name="fk_tickets_target_appointment",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        index=True,
    )

    target_recurring_service_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.recurring_services.id",
            name="fk_tickets_target_recurring_service",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        index=True,
    )

    origin_conversation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.conversations.id", ondelete="RESTRICT"),
        index=True,
    )

    request_json: Mapped[dict] = mapped_column(JSONB)

    # Durable execution guard independent of State.data.
    # SQL NULL means normal execution is not blocked by this field.
    execution_block: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )

    # Prevents duplicate Ticket creation when the same
    # request is submitted multiple times (idempotency).
    request_key: Mapped[str] = mapped_column(String(150))