from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryActionKind, RecoveryConfig
from backend_core.schemas.statuses import StepResultStatus
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.workflow import Contract, StepDefinition
from backend_core.schemas.state import (
    RecordId,
    StateData,
    JobProgress,
)


# Worker-only result status. Recovery-required is a runtime disposition,
# not a persisted Job status. Retain the result shape for the coordinated
# JobFlow refactor; a business decline is a completed Job with an outcome.
JobResultStatus = Literal[
    StepResultStatus,
    "recovery_required",
]


class JobResult(Contract):
    """Represents the result of a JobFlow execution."""

    status: JobResultStatus
    job: JobProgress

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


class StepExecutionContext(Contract):
    """Provides the context required to execute a Step."""

    state_data: StateData
    state_version: int = Field(ge=1)

    job_id: RecordId
    job_attempt_id: RecordId
    lease_token: RecordId

    @model_validator(mode="after")
    def validate_job(self):
        if not any(
            job.id == self.job_id
            for job in self.state_data.jobs
        ):
            raise ValueError(
                "Job does not exist in State"
            )

        return self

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


@dataclass(frozen=True)
class RecoveryBudgetAssessment:
    """Worker-only snapshot of one recovery budget, not an authorisation.

    Counts include durably authorised actions, even when their execution
    later fails. A positive remaining count proves only numerical capacity;
    policy, block identity, ownership, due time and business-effect safety
    must still be checked in the authorisation transaction.
    """

    ticket_id: UUID
    job_id: UUID
    kind: RecoveryActionKind
    step_key: str | None  # None for the Job-wide job reclaim budget.
    max_actions: int
    authorised_actions: int
    delay_seconds: int

    @property
    def remaining_actions(self) -> int:
        # Configuration may have been reduced below historical consumption.
        return max(0, self.max_actions - self.authorised_actions)

    @property
    def exhausted(self) -> bool:
        return self.remaining_actions == 0


@dataclass(frozen=True)
class ReconciliationOwnership:
    """Fresh probe-only ownership observation, not evidence or commit proof.

    The action identifies both source and probe execution records. State
    still selects the source. Revalidate ownership at every later
    guarded write; never use this snapshot to start a normal Step.
    """

    action: RecoveryActionData
    block: ExecutionBlock
    step: StepDefinition
    operation_key: str
    state_version: int
    state_data: StateData
    lease_expires_at: datetime
