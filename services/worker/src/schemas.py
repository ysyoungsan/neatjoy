from typing import Literal
from pydantic import Field, model_validator

from backend_core.schemas.workflow import Contract
from backend_core.schemas.state import (
    RecordId,
    StateData,
    JobProgress,
)


JobResultStatus = Literal[
    "completed",
    "waiting",
    "declined",
    "failed",
    "recovery_required",
]


class JobResult(Contract):
    """Represents the result of a JobFlow execution."""

    status: JobResultStatus
    job: JobProgress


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