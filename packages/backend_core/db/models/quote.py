from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Quote(UUIDMixin, TimestampMixin, Base):
    """
    Represents a specific version of a commercial offer.

    Example of scope_json:
    {
        "service": "bathroom_cleaning",
        "bathroom_count": 2,
        "condition": "regular",
        "estimated_duration_minutes": 120
    }

    Example of terms_json:
    {
        "payment_timing": "after_service_completion"
    }

    Quote.status:
    draft, offered, accepte, rejected, expired and superseded.

    Note: superseded means replaced by a newer version and no longer valid for acceptance.
            Quote	Revision	Scope	        Price	Status
            Q1	    1	        2 bathrooms	    $149	superseded
            Q2	    2	        3 bathrooms	    $199	offered

    Approval status:
    pending, approval, rejected, expired and cancelled

    Example — Expired
    The Worker generates Quote Q1 and gives the customer seven days to accept it. The customer does not respond.
    
    Event	                                        Quote.status	Approval.decision
    Worker creates Quote Q1	                        draft	        —
    Worker presents Quote Q1	                    offered         pending
    Customer does not respond within seven days	    expired	        expired
    
    The customer can no longer accept Q1. The approval request is closed without a customer decision.
    
    Example — Cancelled
    The customer initially requests two bathrooms but changes the request to three bathrooms before accepting the Quote.
    
    Event	                        Quote	Quote.status	Approval	Approval.decision
    Original offer ($149)	        Q1	    offered	        AP1	        pending
    Customer changes requirements	Q1	    superseded	    AP1	        cancelled
    Worker presents revised offer	Q2	    offered	        AP2	        pending
    Customer accepts	            Q2	    accepted	    AP2	        approved

    IMPORTANT:
    Do not modify the scope, price or terms of an issued Quote.
    Create a new Quote revision instead.
    """

    __tablename__ = "quotes"

    __table_args__ = (
        UniqueConstraint(
            "ticket_id",
            "revision",
            name="uq_quotes_ticket_revision",
        ),
        CheckConstraint(
            "revision >= 1",
            name="ck_quotes_revision",
        ),
        CheckConstraint(
            "total_minor >= 0",
            name="ck_quotes_total_minor",
        ),
        CheckConstraint(
            "jsonb_typeof(scope_json) = 'object'",
            name="ck_quotes_scope_json",
        ),
        CheckConstraint(
            "jsonb_typeof(terms_json) = 'object'",
            name="ck_quotes_terms_json",
        ),
        {"schema": "neatjoy"},
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
    )

    revision: Mapped[int] = mapped_column(Integer)

    supersedes_quote_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("neatjoy.quotes.id", ondelete="RESTRICT"),
        index=True,
    )

    scope_json: Mapped[dict] = mapped_column(JSONB)

    terms_json: Mapped[dict] = mapped_column(JSONB)

    total_minor: Mapped[int] = mapped_column(Integer)

    currency: Mapped[str] = mapped_column(String(3))

    status: Mapped[str] = mapped_column(String(30))

    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )