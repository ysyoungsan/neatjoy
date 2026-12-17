from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class TicketType(UUIDMixin, TimestampMixin, Base):
    """
    Example job_plan
    [
        {
            "key": "prepare_quote",
            "workflow_id": "WF1"
        },
        {
            "key": "arrange_booking",
            "workflow_id": "WF2"
        },
        {
            "key": "finalise_service",
            "workflow_id": "WF3"
        }
    ]
    """

    __tablename__ = "ticket_types"

    __table_args__ = (
        UniqueConstraint(
            "key",
            "version",
            name="uq_ticket_types_key_version",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_ticket_types_version",
        ),
        CheckConstraint(
            """
            jsonb_typeof(job_plan) = 'object'
            AND job_plan ? 'jobs'
            AND jsonb_typeof(job_plan->'jobs') = 'array'
            """,
            name="ck_ticket_types_job_plan",
        ),
        Index(
            "uq_ticket_types_active_key",
            "key",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        {"schema": "neatjoy"},
    )

    key: Mapped[str] = mapped_column(String(100))

    name: Mapped[str] = mapped_column(String(150))

    description: Mapped[str | None] = mapped_column(Text)

    version: Mapped[int] = mapped_column(Integer)

    job_plan: Mapped[dict] = mapped_column(JSONB)

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        server_default=text("false"),
    )