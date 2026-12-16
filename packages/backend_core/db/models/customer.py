from sqlalchemy import CheckConstraint, Index, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Customer(UUIDMixin, TimestampMixin, Base):
    """A customer's identity and contact details."""

    __tablename__ = "customers"

    name: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    phone: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(
            "name ~ '[^[:space:]]'",
            name="ck_customers_name_not_blank",
        ),
        Index("uq_customers_email_ci", func.lower(email), unique=True),
        {"schema": "neatjoy"},
    )
