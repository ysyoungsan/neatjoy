
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from .workflow import Contract, Key


# Common types

RecordId = Annotated[UUID, Field(strict=False)]


# Logical statuses

TicketStatus = Literal[
    "open",
    "completed",
    "declined",
    "failed",
]

JobStatus = Literal[
    "idle",
    "running",
    "waiting",
    "completed",
    "declined",
    "failed",
]

StepStatus = Literal[
    "idle",
    "running",
    "waiting",
    "completed",
    "skipped",
    "failed",
]


# Step progress

class StepProgress(Contract):
    """Current logical progress of a Step."""

    key: Key
    status: StepStatus
    step_run_id: RecordId | None = None
    outcome: Key | None = None

    @model_validator(mode="after")
    def validate_progress(self):
        if self.status != "completed" and self.outcome is not None:
            raise ValueError(
                "Outcome is only allowed for completed steps"
            )

        if self.status in ("idle", "skipped"):
            if self.step_run_id is not None:
                raise ValueError(
                    "Idle or skipped steps cannot have a step_run_id"
                )

        elif self.step_run_id is None:
            raise ValueError(
                "Executed steps must have a step_run_id"
            )

        return self


# Job progress

class JobProgress(Contract):
    """Current logical progress of a Job."""

    id: RecordId
    workflow_id: RecordId
    job_context_id: RecordId | None = None
    status: JobStatus

    steps: list[StepProgress] = Field(
        min_length=1
    )

    @model_validator(mode="after")
    def validate_steps(self):
        keys = [step.key for step in self.steps]

        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate step key")

        return self


# Ticket progress

class TicketProgress(Contract):
    """Current logical progress of a Ticket."""

    id: RecordId
    type: Key
    status: TicketStatus


# State data

class StateData(Contract):
    """Persistent execution progress stored in State.data."""

    ticket: TicketProgress

    jobs: list[JobProgress] = Field(
        min_length=1
    )

    outputs: dict[Key, RecordId] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def validate_jobs(self):
        ids = [job.id for job in self.jobs]

        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate job ID")

        return self
