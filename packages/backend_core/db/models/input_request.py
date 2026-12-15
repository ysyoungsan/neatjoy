from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class InputRequest(UUIDMixin, TimestampMixin, Base):
    """
    Represents a request for additional information required
    to continue workflow execution.

    Example of question:
        Could you upload photos of your shower?

    Example of response_json:
    {
        "photos": [
            "uploads/bathroom/photo1.jpg",
            "uploads/bathroom/photo2.jpg"
        ],
        "comment": "There is heavy soap scum."
    }

    Proposed status values
        Status	    Description
        pending	    Waiting for a response.
        responded	Response received.
        cancelled	Information is no longer required.
        expired	    Response deadline has passed.

    IMPORTANT:
    Worker creates the InputRequest.
    Flask validates and records the customer's response.
    Worker resumes execution using the recorded response.
    """

    __tablename__ = "input_requests"

    __table_args__ = (
        {"schema": "neatjoy"},
    )

    step_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.step_runs.id", ondelete="RESTRICT"),
        index=True,
    )

    question: Mapped[str] = mapped_column(Text)

    response_json: Mapped[dict | None] = mapped_column(
        JSONB(none_as_null=True),
    )

    status: Mapped[str] = mapped_column(
        String(30),
        server_default=text("'pending'"),
    )

    responded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )