from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class JobOutput(UUIDMixin, TimestampMixin, Base):
    """
    Represents a saved result produced by a StepRun.

    Supports three output types: value, reference and file.

    Example of value_json (type="value"):
    {
        "condition": "regular",
        "minutes": 120
    }

    Example of value_json (type="reference"):
    {
        "entity": "Quote",
        "id": "Q1"
    }

    Example of value_json (type="file"):
    {
        "path": "quotes/Q1.pdf"
    }

    Example records
    ID	    job_id	produced_by_step_run_id	key	                    type
    OUT1	J1	    SR2	                    condition_assessment	value
    OUT2	J1	    SR3	                    quote	                reference
    OUT3	J1	    SR5	                    approval	            reference
    OUT4	J2	    SR7	                    appointment	            reference
    OUT5	J2	    SR8	                    payment	                reference
    
    How State uses JobOutput
    State.data stores references to JobOutput records rather than duplicating their contents.
    {
        "outputs": {
            "condition_assessment": "OUT1",
            "quote": "OUT2",
            "approval": "OUT3"
        }
    }
    """

    __tablename__ = "job_outputs"

    __table_args__ = (
        CheckConstraint(
            "type IN ('value', 'reference', 'file')",
            name="ck_job_outputs_type",
        ),
        {"schema": "neatjoy"},
    )

    job_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.jobs.id", ondelete="RESTRICT"),
        index=True,
    )

    produced_by_step_run_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.step_runs.id", ondelete="RESTRICT"),
        index=True,
    )

    key: Mapped[str] = mapped_column(String(100))

    type: Mapped[str] = mapped_column(String(30))

    value_json: Mapped[dict] = mapped_column(JSONB)