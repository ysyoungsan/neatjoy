from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ..mixins import UUIDMixin, TimestampMixin


class Appointment(UUIDMixin, TimestampMixin, Base):
    """
    Represents a scheduled physical cleaning visit.

    Supports both one-off and recurring cleaning services.

    Example of one-off appointment:
        ticket_id: T1
        quote_id: Q1
        recurring_service_id: None
        recurring_service_revision_id: None
        occurrence_key: None
        status: confirmed

    Example of recurring appointment:
        ticket_id: T2
        quote_id: Q2
        recurring_service_id: RS1
        recurring_service_revision_id: REV1
        occurrence_key: 2027-01-07T10:00
        status: confirmed

    IMPORTANT:
    - ticket_id identifies the original creator Ticket.
    - A one-off booking Ticket creates at most one Appointment.
    - Both recurring service references must be populated
      for recurring appointments or null for one-off appointments.
    - occurrence_key must not change when an Appointment
      is rescheduled.
    """

    __tablename__ = "appointments"

    __table_args__ = (
        Index(
            "uq_appointments_one_off_ticket",
            "ticket_id",
            unique=True,
            postgresql_where=text(
                "recurring_service_id IS NULL"
            ),
        ),
        UniqueConstraint(
            "recurring_service_id",
            "occurrence_key",
            name="uq_appointments_service_occurrence",
        ),
        CheckConstraint(
            "ends_at > starts_at",
            name="ck_appointments_schedule",
        ),
        CheckConstraint(
            """
            (
                recurring_service_id IS NULL
                AND recurring_service_revision_id IS NULL
            )
            OR
            (
                recurring_service_id IS NOT NULL
                AND recurring_service_revision_id IS NOT NULL
            )
            """,
            name="ck_appointments_recurring_references",
        ),
        CheckConstraint(
            """
            (
                recurring_service_id IS NULL
                AND occurrence_key IS NULL
            )
            OR
            (
                recurring_service_id IS NOT NULL
                AND occurrence_key IS NOT NULL
            )
            """,
            name="ck_appointments_occurrence_key",
        ),
        {"schema": "neatjoy"},
    )

    ticket_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.tickets.id", ondelete="RESTRICT"),
        index=True,
    )

    quote_id: Mapped[UUID] = mapped_column(
        ForeignKey("neatjoy.quotes.id", ondelete="RESTRICT"),
        index=True,
    )

    recurring_service_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.recurring_services.id",
            ondelete="RESTRICT",
        ),
    )

    recurring_service_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.recurring_service_revisions.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    payment_method_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "neatjoy.payment_methods.id",
            ondelete="RESTRICT",
        ),
        index=True,
    )

    occurrence_key: Mapped[str | None] = mapped_column(
        String(150),
    )

    starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )

    ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
    )

    status: Mapped[str] = mapped_column(String(30))

    hold_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )