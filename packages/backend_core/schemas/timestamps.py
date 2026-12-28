"""Timezone-aware timestamps shared by persisted JSON contracts."""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, BeforeValidator


def _parse_timestamp(value: object) -> datetime:
    # PostgreSQL JSONB returns ISO strings. Never interpret numbers as epochs.
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value
    raise ValueError("Expected a datetime or ISO datetime string")


UtcTimestamp = Annotated[
    AwareDatetime,
    BeforeValidator(_parse_timestamp),
    AfterValidator(lambda value: value.astimezone(timezone.utc)),
]
