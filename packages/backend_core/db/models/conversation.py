from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    String,
    text,
)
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
