from uuid import UUID

from sqlalchemy import (
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class RecurringService(UUIDMixin, TimestampMixin, Base):
    """
    Represents a permanent recurring cleaning arrangement.

    Example:
        customer_property_id: CP1
        created_by_ticket_id: T1
        status: active

    Status	Description
    active	Recurring cleaning is active.
    paused	Recurring cleaning is temporarily suspended.
    cancelled	Recurring arrangement has permanently ended.

    IMPORTANT:
    - The RecurringService identity remains unchanged when
      the service configuration changes.
    - Schedule, scope, pricing and payment method are
      managed through RecurringServiceRevision.
    - created_by_ticket_id must not change.
    """

    __tablename__ = "recurring_services"

    __table_args__ = (
        UniqueConstraint(
            "created_by_ticket_id",
            name="uq_recurring_services_created_by_ticket",
        ),
        {"schema": "neatjoy"},
    )

    customer_property_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "neatjoy.customer_properties.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    created_by_ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey(
            "neatjoy.tickets.id",
            ondelete="RESTRICT",
        ),
    )

    status: Mapped[str] = mapped_column(String(30))