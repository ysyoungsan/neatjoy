"""Timezone-aware timestamps shared by persisted JSON contracts."""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, BeforeValidator


class TimestampValidator:
    @staticmethod
    def parse(value: object) -> datetime:
        # PostgreSQL JSONB returns ISO strings. Never interpret numbers as epochs.
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        if isinstance(value, datetime):
            return value
        raise ValueError("Expected a datetime or ISO datetime string")

    @staticmethod
    def to_utc(value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


UtcTimestamp = Annotated[
    AwareDatetime,
    BeforeValidator(TimestampValidator.parse),
    AfterValidator(TimestampValidator.to_utc),
]
