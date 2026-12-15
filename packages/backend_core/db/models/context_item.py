from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class ContextItem(UUIDMixin, TimestampMixin, Base):
    """
    Represents a versioned, reusable piece of business
    knowledge, rules or instructions.

    Example of content_json:

    {
        "service": "regular_bathroom_cleaning",
        "bathroom_count": 2,
        "total_minor": 14900,
        "currency": "AUD",
        "estimated_duration_minutes": 120
    }

    Column descriptions
        Column	        Purpose
        key	            Stable identifier for reusable context
        version	        Version of the context
        kind	        Category of information
        content_json	Actual rules, knowledge or instructions
        is_active	    Whether this version is available for new context selections
    
    Example records
        ID	key	                    version	    kind	    is_active
        CI1	service_rules	        1	        rule	    true
        CI2	pricing_rules	        1	        rule	    false
        CI3	pricing_rules	        2	        rule	    true
        CI4	booking_policy	        1	        policy	    true
        CI5	availability_rules	    1	        rule	    true
        CI6	condition_assessment	1	        instruction	true

    Note: A ContextItem can be deactivated even if an existing JobContext references it.
          is_active controls whether a ContextItem is available for new context selections, 
          not whether existing Jobs can continue using it.
    """

    __tablename__ = "context_items"

    __table_args__ = (
        UniqueConstraint(
            "key",
            "version",
            name="uq_context_items_key_version",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_context_items_version",
        ),
        CheckConstraint(
            "jsonb_typeof(content_json) = 'object'",
            name="ck_context_items_content_json",
        ),
        {"schema": "neatjoy"},
    )

    key: Mapped[str] = mapped_column(String(100))

    version: Mapped[int] = mapped_column(Integer)

    kind: Mapped[str] = mapped_column(String(50))

    content_json: Mapped[dict] = mapped_column(JSONB)

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        server_default=text("false"),
    )