from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Session(UUIDMixin, TimestampMixin, Base):
    """
    Represents a guest or authenticated customer session.

    Example of a guest session:
        session_type: guest
        customer_id: None
        revoked_at: None

    Example of an authenticated session:
        session_type: authenticated
        customer_id: C1
        revoked_at: None

    IMPORTANT:
    - Store only the hash of the session token.
    - Never store the original session token.
    - Session expiry does not terminate Ticket execution.
    - Create a new session when a guest becomes authenticated.
    """

    __tablename__ = "sessions"

    __table_args__ = (
        UniqueConstraint(
            "token_hash",
            name="uq_sessions_token_hash",
        ),
        CheckConstraint(
            """
            (
                session_type = 'guest'
                AND customer_id IS NULL
            )
            OR
            (
                session_type = 'authenticated'
                AND customer_id IS NOT NULL
            )
            """,
            name="ck_sessions_type_customer",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_sessions_expiry",
        ),
        {"schema": "neatjoy"},
    )

    session_type: Mapped[str] = mapped_column(String(30))

    customer_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.customers.id", ondelete="RESTRICT"),
        index=True,
    )

    token_hash: Mapped[str] = mapped_column(String(64))

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )

    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )

    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )