from uuid import UUID

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Job(UUIDMixin, TimestampMixin, Base):
    """
    Represents a unit of work belonging to a Ticket.

    Each Job references a fixed Workflow version.

    Example:
        ticket_id: T1
        workflow_id: WF1
        name: Prepare quote
        creation_key: plan:0

    Job execution progress is maintained in State.data.
    """

    __tablename__ = "jobs"

    __table_args__ = (
        UniqueConstraint(
            "ticket_id",
            "creation_key",
            name="uq_jobs_ticket_creation_key",
        ),
        {"schema": "neatjoy"},
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
    )

    workflow_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.workflows.id", ondelete="RESTRICT"),
        index=True,
    )

    name: Mapped[str] = mapped_column(String(150))

    # What is creation_key?
    # A stable identifier used to prevent the Worker from creating duplicate Jobs during Ticket initialization.
    # The combination of ticket_id and creation_key must be unique
    creation_key: Mapped[str] = mapped_column(String(150))