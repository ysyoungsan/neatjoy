"""Durable recovery scheduling and authorisation record (shape only)."""

from datetime import datetime, timezone

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from .recovery import RecoveryActionKind
from .state import RecordId
from .workflow import Contract, Key


class RecoveryActionData(Contract):
    """One scheduled, authorised or cancelled recovery action.

    Authorisation, not scheduling, consumes a budget. An authorised action
    links to the new execution records created in the same transaction.
    A claim retry starts a JobAttempt without a StepRun; a Step retry or
    reconciliation starts both. The source identifies the interrupted work.

    The block ID identifies a particular execution-block generation, not
    a foreign key to another table. Uniqueness, row ownership, the current
    block, pinned policy, database time, budgets, effect safety and allowed
    transitions must be checked at persistence/authorisation boundaries.
    A valid snapshot alone confers no authority to execute.
    """

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    id: RecordId
    job_id: RecordId
    kind: RecoveryActionKind
    step_key: Key = Field(max_length=100)
    execution_block_id: RecordId
    source_job_attempt_id: RecordId
    source_step_run_id: RecordId | None = None
    target_job_attempt_id: RecordId | None = None
    target_step_run_id: RecordId | None = None
    created_at: AwareDatetime
    not_before: AwareDatetime
    authorised_at: AwareDatetime | None = None
    cancelled_at: AwareDatetime | None = None

    @field_validator("created_at", "not_before", "authorised_at", "cancelled_at", mode="before")
    @classmethod
    def parse_timestamp(cls, value):
        # Match the existing ExecutionBlock contract: accept ISO datetimes,
        # not epoch numbers or implicit timestamps. AwareDatetime rejects
        # missing offsets, and required fields reject None.
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("Timestamp must be an ISO datetime") from exc
        raise ValueError("Timestamp must be a datetime or ISO datetime string")

    @field_validator("created_at", "not_before", "authorised_at", "cancelled_at")
    @classmethod
    def normalise_timestamp(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def validate_lifecycle(self):
        if self.not_before < self.created_at:
            raise ValueError("not_before cannot precede created_at")
        if self.cancelled_at is not None:
            if self.authorised_at is not None:
                raise ValueError("An action cannot be both authorised and cancelled")
            if self.cancelled_at < self.created_at:
                raise ValueError("cancelled_at cannot precede created_at")

        needs_step_run = self.kind != "claim_retry"
        if (self.source_step_run_id is not None) != needs_step_run:
            raise ValueError("source_step_run_id must match the recovery kind")

        if self.authorised_at is None:
            if self.target_job_attempt_id is not None or self.target_step_run_id is not None:
                raise ValueError("Target execution IDs require authorised_at")
            return self

        if self.authorised_at < self.not_before:
            raise ValueError("authorised_at cannot precede not_before")
        if self.target_job_attempt_id is None:
            raise ValueError("Authorised recovery requires target_job_attempt_id")
        if (self.target_step_run_id is not None) != needs_step_run:
            raise ValueError("target_step_run_id must match the authorised recovery kind")
        if self.source_job_attempt_id == self.target_job_attempt_id:
            raise ValueError("Source and target JobAttempt IDs must differ")
        if needs_step_run and self.source_step_run_id == self.target_step_run_id:
            raise ValueError("Source and target StepRun IDs must differ")

        return self
