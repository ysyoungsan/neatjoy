
from typing import Annotated
from uuid import UUID

from pydantic import Field, model_validator

from .statuses import (
    JobStatus,
    StepStatus,
    TicketClosureReason,
    TicketStatus,
)
from .workflow import Contract, Key


# Common types

RecordId = Annotated[UUID, Field(strict=False)]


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
    outcome: Key | None = None

    steps: list[StepProgress] = Field(
        min_length=1
    )

    @model_validator(mode="after")
    def validate_steps(self):
        if self.status != "completed" and self.outcome is not None:
            raise ValueError(
                "Outcome is only allowed for completed jobs"
            )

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
    closure_reason: TicketClosureReason | None = None

    @model_validator(mode="after")
    def validate_closure(self):
        if self.status == "closed":
            if self.closure_reason is None:
                raise ValueError(
                    "Closed tickets must have a closure_reason"
                )
        elif self.closure_reason is not None:
            raise ValueError(
                "closure_reason is only allowed for closed tickets"
            )

        return self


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

    def require_initial(self) -> None:
        if self.ticket.status != "open" or self.outputs or any(
            job.status != "idle" or job.job_context_id is not None
            or any(step.status != "idle" for step in job.steps)
            for job in self.jobs
        ):
            raise ValueError("Initial State requires an open Ticket and untouched Jobs")

    @model_validator(mode="after")
    def validate_jobs(self):
        ids = [job.id for job in self.jobs]

        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate job ID")

        return self
