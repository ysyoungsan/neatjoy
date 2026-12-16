from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Feedback(UUIDMixin, TimestampMixin, Base):
    """
    Represents feedback provided by a Customer.

    Example:
        customer_property_id: CP1
        appointment_id: A1
        rating: 5
        comment: Excellent bathroom cleaning.

    IMPORTANT:
    Feedback can exist independently of a Ticket.
    A Ticket may reference Feedback for follow-up actions.
    """

    __tablename__ = "feedback"

    __table_args__ = (
        UniqueConstraint(
            "id",
            "customer_property_id",
            name="uq_feedback_id_customer_property",
        ),
        CheckConstraint(
            "rating IS NULL OR rating BETWEEN 1 AND 5",
            name="ck_feedback_rating",
        ),
        CheckConstraint(
            """
            rating IS NOT NULL
            OR (comment IS NOT NULL AND btrim(comment) <> '')
            """,
            name="ck_feedback_content",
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

    rating: Mapped[int | None] = mapped_column(Integer)

    comment: Mapped[str | None] = mapped_column(Text)