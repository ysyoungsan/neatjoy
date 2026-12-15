from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Integer,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class State(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "states"

    __table_args__ = (
        UniqueConstraint(
            "ticket_id",
            name="uq_states_ticket_id",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_states_version",
        ),
        CheckConstraint(
            "jsonb_typeof(data) = 'object'",
            name="ck_states_data",
        ),
        {"schema": "neatjoy"},
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
    )

    data: Mapped[dict] = mapped_column(JSONB)

    version: Mapped[int] = mapped_column(
        Integer,
        server_default=text("1"),
    )