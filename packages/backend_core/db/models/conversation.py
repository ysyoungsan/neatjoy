from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Conversation(UUIDMixin, TimestampMixin, Base):
    """
    Represents a conversation between a customer or guest
    and Joy.

    Example of a guest conversation:
        guest_session_id: S1
        customer_id: None
        status: open

    Example of an authenticated conversation:
        guest_session_id: None
        customer_id: C1
        status: open

    Status	Meaning
    open	Conversation is available for continued communication.
    closed	Conversation has been closed.

    IMPORTANT:
    - A Conversation must have exactly one owner.
    - A Conversation can exist without a Ticket.
    - Closing a Conversation does not terminate its Tickets.
    - Conversation and Ticket execution are independent.
    """

    __tablename__ = "conversations"

    __table_args__ = (
        CheckConstraint(
            """
            (
                guest_session_id IS NOT NULL
                AND customer_id IS NULL
            )
            OR
            (
                guest_session_id IS NULL
                AND customer_id IS NOT NULL
            )
            """,
            name="ck_conversations_owner",
        ),
        CheckConstraint(
            "status IN ('open', 'closed')",
            name="ck_conversations_status",
        ),
        CheckConstraint(
            "booking_draft IS NULL OR jsonb_typeof(booking_draft) = 'object'",
            name="ck_conversations_booking_draft",
        ),
        CheckConstraint(
            "booking_revision >= 0",
            name="ck_conversations_booking_revision",
        ),
        CheckConstraint(
            "selected_customer_property_id IS NULL OR customer_id IS NOT NULL",
            name="ck_conversations_property_requires_customer",
        ),
        ForeignKeyConstraint(
            ["selected_customer_property_id", "customer_id"],
            ["neatjoy.customer_properties.id", "neatjoy.customer_properties.customer_id"],
            name="fk_conversations_selected_customer_property",
            ondelete="RESTRICT",
        ),
        {"schema": "neatjoy"},
    )

    guest_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.guest_sessions.id", ondelete="RESTRICT"),
        index=True,
    )

    customer_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.customers.id", ondelete="RESTRICT"),
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        server_default=text("'open'"),
    )

    booking_draft: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    selected_customer_property_id: Mapped[UUID | None] = mapped_column(index=True)
    booking_revision: Mapped[int] = mapped_column(Integer, server_default=text("0"))
