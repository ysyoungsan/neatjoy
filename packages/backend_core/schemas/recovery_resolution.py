"""Final decision recorded in the interrupted JobAttempt's recovery_json."""

from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from .state import RecordId
from .timestamps import UtcTimestamp
from .workflow import Contract


class RecoveryResolution(Contract):
    """Record one verified resolution on the original failed attempt.

    Leave recovery_json SQL NULL while unresolved. The recovery service verifies
    ownership, evidence, and retry safety before recording this decision.
    """

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    resolution: Literal[
        "expired_ownership_released",
        "step_retry_allowed",
        "confirmed_completed",
    ]
    resolved_at: UtcTimestamp
    resolved_by: str
    source_step_run_id: RecordId | None = Field(default=None, exclude_if=lambda v: v is None)
    reconciliation_ticket_id: RecordId | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("resolved_by")
    @classmethod
    def validate_resolver(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("resolved_by must be nonblank without surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_references(self):
        if self.resolution == "expired_ownership_released":
            if self.source_step_run_id is not None or self.reconciliation_ticket_id is not None:
                raise ValueError("Ownership release cannot reference a StepRun or reconciliation Ticket")
        elif self.source_step_run_id is None:
            raise ValueError("Step resolutions require source_step_run_id")

        if self.resolution == "confirmed_completed" and self.reconciliation_ticket_id is None:
            raise ValueError("Confirmed completion requires reconciliation_ticket_id")

        return self
