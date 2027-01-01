from uuid import UUID

from sqlalchemy import Boolean, UniqueConstraint, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class BusinessOwner(UUIDMixin, TimestampMixin, Base):
    """A manually provisioned owner identified by their Supabase Auth user ID."""

    __tablename__ = "business_owners"

    __table_args__ = (
        UniqueConstraint("auth_user_id", name="uq_business_owners_auth_user_id"),
        {"schema": "neatjoy"},
    )

    auth_user_id: Mapped[UUID] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
