from uuid import UUID

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class JobContextItem(UUIDMixin, TimestampMixin, Base):
    """
    Associates a JobContext with a specific ContextItem version.

    IMPORTANT:
    Existing Jobs continue using their selected ContextItem
    versions even if those versions become inactive.
    """

    __tablename__ = "job_context_items"

    __table_args__ = (
        UniqueConstraint(
            "job_context_id",
            "context_item_id",
            name="uq_job_context_items_context_item",
        ),
        {"schema": "neatjoy"},
    )

    job_context_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.job_contexts.id", ondelete="RESTRICT"),
    )

    context_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.context_items.id", ondelete="RESTRICT"),
        index=True,
    )