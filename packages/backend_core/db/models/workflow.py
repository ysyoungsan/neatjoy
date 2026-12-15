from sqlalchemy import (
    Boolean,
    CheckConstraint,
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


class Workflow(UUIDMixin, TimestampMixin, Base):
    """
    Defines a versioned, reusable procedure for executing a Job.

    Each Job references a specific Workflow version.

    Example of definition (JSONB):
    {
        "steps": [
            {
                "key": "validate_request",
                "name": "Validate request",
                "type": "function",
                "handler": "validate_request"
            },
            {
                "key": "assess_condition",
                "name": "Assess condition",
                "type": "agent",
                "handler": "assess_condition"
            }
        ]
    }
    """
    
    __tablename__ = "workflows"

    __table_args__ = (
        UniqueConstraint(
            "key",
            "version",
            name="uq_workflows_key_version",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_workflows_version",
        ),
        CheckConstraint(
            """
            jsonb_typeof(definition) = 'object'
            AND definition ? 'steps'
            AND jsonb_typeof(definition->'steps') = 'array'
            """,
            name="ck_workflows_definition",
        ),
        {"schema": "neatjoy"},
    )

    key: Mapped[str] = mapped_column(String(100))

    name: Mapped[str] = mapped_column(String(150))

    description: Mapped[str | None] = mapped_column(Text)

    version: Mapped[int] = mapped_column(Integer)

    definition: Mapped[dict] = mapped_column(JSONB)

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        server_default=text("false"),
    )