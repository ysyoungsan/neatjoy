from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryConfig
from backend_core.schemas.statuses import StepResultStatus
from backend_core.schemas.workflow import Contract
from backend_core.schemas.state import (
    RecordId,
    StateData,
    JobProgress,
)


# Worker-only result status. Recovery-required is a runtime disposition,
# not a persisted Job status. A business decline is a completed Job with an outcome.
JobResultStatus = Literal[
    StepResultStatus,
    "recovery_required",
]


class JobResult(Contract):
    """Represents the result of a JobFlow execution."""

    status: JobResultStatus
    job: JobProgress
    state_version: int = Field(ge=1)

    @model_validator(mode="after")
    def validate_result(self):
        if (
            self.status != "recovery_required"
            and self.status != self.job.status
        ):
            raise ValueError(
                "JobResult status must match the Job progress status"
            )

        return self


class TicketResult(Contract):
    """TicketFlow requests finalisation. Only the manager can report committed closure."""

    ticket_id: RecordId
    disposition: Literal["initialise", "no_work", "waiting", "failed", "recovery_required", "finalise", "closed"]
    state_version: int | None = Field(default=None, ge=1)
    closure_reason: Literal["completed", "declined"] | None = None

    @model_validator(mode="after")
    def validate_result(self):
        if (self.disposition in ("finalise", "closed")) != (self.closure_reason is not None):
            raise ValueError("Finalisation and closure require a closure reason")
        if self.disposition not in ("initialise", "no_work") and self.state_version is None:
            raise ValueError("Ticket progress requires a State version")
        return self


@dataclass(frozen=True, slots=True)
class StepIdentity:
    """Committed execution identifiers available to a business handler."""

    ticket_id: UUID
    job_id: UUID
    job_attempt_id: UUID
    step_run_id: UUID
    step_key: str
    operation_key: str


class StepExecutionContext(Contract):
    """Provides the context required to execute a Step."""

    state_data: StateData
    state_version: int = Field(ge=1)

    identity: StepIdentity
    lease_token: RecordId
    wait_response_id: RecordId | None = None

    @model_validator(mode="after")
    def validate_job(self):
        if self.identity.ticket_id != self.state_data.ticket.id:
            raise ValueError("Step identity does not belong to this Ticket")
        if not any(
            job.id == self.job_id
            for job in self.state_data.jobs
        ):
            raise ValueError(
                "Job does not exist in State"
            )

        return self

    @property
    def job_id(self) -> UUID:
        return self.identity.job_id

    @property
    def job_attempt_id(self) -> UUID:
        return self.identity.job_attempt_id

    @property
    def operation_key(self) -> str:
        return self.identity.operation_key

    @property
    def job(self) -> JobProgress:
        return next(
            job
            for job in self.state_data.jobs
            if job.id == self.job_id
        )


# Worker-only recovery assessment vocabulary, not persistent lifecycle status.
RecoveryDisposition = Literal[
    "not_initialised",
    "recovery_not_required",
    "active_lease",
    "execution_blocked",
    "expired_attempt_without_running_step",
    "expired_attempt_with_running_step",
    "expired_attempt_pending_finalisation",
    "quarantine_required",
]


@dataclass(frozen=True)
class RecoveryAssessment:
    """An observation, not a claim, resolution or persisted lifecycle status."""

    disposition: RecoveryDisposition
    ticket_id: UUID
    state_version: int | None = None
    job_id: UUID | None = None
    job_attempt_id: UUID | None = None
    step_key: str | None = None
    source_step_run_id: UUID | None = None
    lease_expires_at: datetime | None = None
    recovery_config: RecoveryConfig | None = None
    block: ExecutionBlock | None = None
    error: ErrorData | None = None
