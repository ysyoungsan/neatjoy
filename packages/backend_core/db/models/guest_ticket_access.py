from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class GuestTicketAccess(UUIDMixin, TimestampMixin, Base):
    """
    Grants a guest Session temporary access to a Ticket.

    Example:
        session_id: S1
        ticket_id: T1
        revoked_at: None

    IMPORTANT:
    - Only guest Sessions can receive this access grant.
    - Access requires a valid, unexpired Session.
    - Revoke access when the guest claims the Ticket
      after successful authentication.
    - Revoking access does not terminate Ticket execution.
    """

    __tablename__ = "guest_ticket_access"

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            "ticket_id",
            name="uq_guest_ticket_access_session_ticket",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name="ck_guest_ticket_access_revoked_at",
        ),
        {"schema": "neatjoy"},
    )

    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.sessions.id", ondelete="RESTRICT"),
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
        index=True,
    )

    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )