from uuid import UUID

from sqlalchemy import (
    ForeignKey,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Complaint(UUIDMixin, TimestampMixin, Base):
    """
    Represents a problem reported by a Customer.

    Example:
        customer_property_id: CP1
        appointment_id: A1
        description: Shower screen was not cleaned properly.

    IMPORTANT:
    A Complaint may exist without a Ticket.

    Multiple Tickets can handle the same Complaint,
    such as investigation, resolution or compensation.

    A Ticket referencing a Complaint must have the
    same customer_property_id as the Complaint.
    """

    __tablename__ = "complaints"

    __table_args__ = (
        UniqueConstraint(
            "id",
            "customer_property_id",
            name="uq_complaints_id_customer_property",
        ),
        {"schema": "neatjoy"},
    )

    customer_property_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "neatjoy.customer_properties.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    appointment_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.appointments.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    description: Mapped[str] = mapped_column(Text)