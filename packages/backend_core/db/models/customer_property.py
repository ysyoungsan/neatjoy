from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class CustomerProperty(UUIDMixin, TimestampMixin, Base):
    """An association between a customer and a property."""

    __tablename__ = "customer_properties"

    __table_args__ = (
        UniqueConstraint(
            "customer_id",
            "property_id",
            name="uq_customer_properties_customer_property",
        ),
        # Allow a conversation to reference only its own customer's property link.
        UniqueConstraint("id", "customer_id", name="uq_customer_properties_id_customer"),
        CheckConstraint(
            "role ~ '[^[:space:]]'",
            name="ck_customer_properties_role_not_blank",
        ),
        {"schema": "neatjoy"},
    )

    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.customers.id", ondelete="RESTRICT"),
    )

    property_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.properties.id", ondelete="RESTRICT"),
        index=True,
    )

    # Customer's relationship to the property.
    # Examples: owner, tenant, property_manager.
    role: Mapped[str] = mapped_column(Text)
