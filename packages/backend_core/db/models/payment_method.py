from uuid import UUID

from sqlalchemy import (
    Boolean,
    ForeignKey,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class PaymentMethod(UUIDMixin, TimestampMixin, Base):
    """
    Represents a registered payment method belonging to a Customer.

    Example:
        customer_id: C1
        provider: stripe
        provider_reference: pm_example123
        card_brand: visa
        card_last4: 4242
        is_active: True

    IMPORTANT:
    Never store full card numbers or CVC.
    Deactivating a PaymentMethod must not affect historical
    Payment records.
    """

    __tablename__ = "payment_methods"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_reference",
            name="uq_payment_methods_provider_reference",
        ),
        {"schema": "neatjoy"},
    )

    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.customers.id", ondelete="RESTRICT"),
        index=True,
    )

    provider: Mapped[str] = mapped_column(String(50))

    provider_reference: Mapped[str] = mapped_column(String(255))

    card_brand: Mapped[str | None] = mapped_column(String(30))

    card_last4: Mapped[str | None] = mapped_column(String(4))

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        server_default=text("false"),
    )