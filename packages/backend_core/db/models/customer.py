from sqlalchemy import CheckConstraint, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Customer(UUIDMixin, TimestampMixin, Base):
    """A customer's identity and contact details."""

    __tablename__ = "customers"

    __table_args__ = (
        CheckConstraint(
            "name ~ '[^[:space:]]'",
            name="ck_customers_name_not_blank",
        ),
        {"schema": "neatjoy"},
    )

    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text, unique=True)
    phone: Mapped[str | None] = mapped_column(Text)