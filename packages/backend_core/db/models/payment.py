from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Payment(UUIDMixin, TimestampMixin, Base):
    """
    Represents a payment operation associated with an Appointment.

    Example:
        appointment_id: A1
        provider: stripe
        provider_reference: pi_example123
        amount_minor: 14900
        currency: AUD
        purpose: charge
        status: succeeded
        idempotency_key: appointment:A1:charge:1

    IMPORTANT:
    Registering a payment method is not a Payment transaction.

    Reuse the same idempotency_key when retrying
    the same payment operation to prevent duplicate charges.
    """

    __tablename__ = "payments"

    __table_args__ = (
        UniqueConstraint(
            "idempotency_key",
            name="uq_payments_idempotency_key",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_payments_amount_minor",
        ),
        Index(
            "ix_payments_provider_reference",
            "provider",
            "provider_reference",
        ),
        {"schema": "neatjoy"},
    )

    appointment_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.appointments.id", ondelete="RESTRICT"),
        index=True,
    )

    payment_method_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.payment_methods.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    provider: Mapped[str] = mapped_column(String(50))

    provider_reference: Mapped[str | None] = mapped_column(
        String(255),
    )

    amount_minor: Mapped[int] = mapped_column(Integer)

    currency: Mapped[str] = mapped_column(String(3))

    purpose: Mapped[str] = mapped_column(String(30))

    status: Mapped[str] = mapped_column(String(30))

    idempotency_key: Mapped[str] = mapped_column(String(150))

    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )