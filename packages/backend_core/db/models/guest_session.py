from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class GuestSession(UUIDMixin, TimestampMixin, Base):
    """Grants a guest access to their conversations with Joy.

    Store only the token hash. Revoke guest access when the conversation
    is transferred to a signed-in customer.
    """

    __tablename__ = "guest_sessions"

    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_guest_sessions_token_hash"),
        CheckConstraint("expires_at > created_at", name="ck_guest_sessions_expiry"),
        {"schema": "neatjoy"},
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
