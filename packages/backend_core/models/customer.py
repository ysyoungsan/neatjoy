from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import FetchedValue

from .base import Base


class Customer(Base):
    """A customer's identity and contact details."""

    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint("name ~ '[^[:space:]]'", name="ck_customers_name_not_blank"),
        {"schema": "neatjoy"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), server_onupdate=FetchedValue()
    )
