from sqlalchemy import CheckConstraint, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Property(UUIDMixin, TimestampMixin, Base):
    """A physical service location."""

    __tablename__ = "properties"

    __table_args__ = (
        CheckConstraint(
            "street_address ~ '[^[:space:]]'",
            name="ck_properties_street_address_not_blank",
        ),
        CheckConstraint(
            "suburb ~ '[^[:space:]]'",
            name="ck_properties_suburb_not_blank",
        ),
        CheckConstraint(
            "postcode ~ '[^[:space:]]'",
            name="ck_properties_postcode_not_blank",
        ),
        CheckConstraint(
            "region ~ '[^[:space:]]'",
            name="ck_properties_region_not_blank",
        ),
        CheckConstraint(
            "country_code ~ '^[A-Z]{2}$'",
            name="ck_properties_country_code_format",
        ),
        CheckConstraint(
            "country_code <> 'AU' OR postcode ~ '^[0-9]{4}$'",
            name="ck_properties_au_postcode_format",
        ),
        CheckConstraint(
            "timezone ~ '[^[:space:]]'",
            name="ck_properties_timezone_not_blank",
        ),
        {"schema": "neatjoy"},
    )

    street_address: Mapped[str] = mapped_column(Text)
    suburb: Mapped[str] = mapped_column(Text)
    postcode: Mapped[str] = mapped_column(Text)
    region: Mapped[str] = mapped_column(Text)

    country_code: Mapped[str] = mapped_column(
        String(2),
        server_default=text("'AU'"),
    )

    timezone: Mapped[str] = mapped_column(
        Text,
        server_default=text("'Australia/Sydney'"),
    )

    access_notes: Mapped[str | None] = mapped_column(Text)