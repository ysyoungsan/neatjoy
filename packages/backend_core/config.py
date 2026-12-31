"""Booking settings shared by the API and the publication command."""

import os

from pydantic import TypeAdapter

from backend_core.schemas.reconciliation import RECONCILIATION_TYPE
from backend_core.schemas.workflow import Key


class BookingConfig:
    @staticmethod
    def validate_key(value: str) -> str:
        key = TypeAdapter(Key).validate_python(value)
        if len(key) > 100 or key == RECONCILIATION_TYPE:
            raise ValueError("Invalid booking configuration key")
        return key

    @classmethod
    def ticket_type_key(cls) -> str:
        return cls.validate_key(os.getenv("BOOKING_TICKET_TYPE_KEY", "booking"))
