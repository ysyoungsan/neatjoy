"""Durable Ticket-level execution block; independent of State.data."""

from pydantic import ConfigDict, Field, field_validator, model_validator

from .errors import ErrorData
from .recovery import RecoveryPolicy
from .state import RecordId
from .timestamps import UtcTimestamp
from .workflow import Contract, Key


class ExecutionBlock(Contract):
    """Why normal Ticket execution must not continue.

    Persist the JSON representation on Ticket.execution_block (or SQL NULL
    when unblocked). A Ticket-level quarantine needs no valid State or
    Job/Step references. Retry requires a Job and Step; reconciliation also
    requires a source StepRun. A claim retry has no source StepRun.

    id identifies one block generation. Legacy manual/reconcile blocks may
    lack an ID; reading them must not generate an identity or grant recovery
    authority. New writes require an explicit, freshly allocated UUID.

    policy describes the required resolution route, not permission to
    execute or the original pinned RecoveryConfig. Retry holds normal
    execution while awaiting authorised recovery; exhausted budgets require
    manual resolution. A block never authorises a retry, reconciliation claim,
    or business effect. not_before delays recovery. Reaching it does not
    clear the block or grant permission to execute.

    This validates shape only, not database existence, reference ownership,
    lease validity or evidence. Revalidate before persisting or resolving;
    block updates and clearing must be coordinated under the Ticket lock.
    """

    model_config = ConfigDict(
        frozen=True,
        revalidate_instances="always",
    )

    id: RecordId | None = None
    job_id: RecordId | None = None
    step_key: Key | None = None
    source_step_run_id: RecordId | None = None
    error: ErrorData
    policy: RecoveryPolicy = "manual"
    created_at: UtcTimestamp
    # Preserve the exact JSON of existing blocks for locked comparisons.
    not_before: UtcTimestamp | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("error", mode="before")
    @classmethod
    def revalidate_error(cls, value):
        # ErrorData does not revalidate instances by default. Copy its data
        # and validate to catch model_copy(update=...) or mutation and avoid
        # sharing the caller's mutable diagnostic object.
        if isinstance(value, ErrorData):
            return ErrorData.model_validate(value.model_dump(mode="python"))
        return value

    @model_validator(mode="after")
    def validate_scope(self):
        if self.not_before is not None and self.not_before < self.created_at:
            raise ValueError("not_before cannot precede created_at")

        if self.step_key is not None and self.job_id is None:
            raise ValueError("step_key requires job_id")

        if self.source_step_run_id is not None and (
            self.job_id is None or self.step_key is None
        ):
            raise ValueError("source_step_run_id requires job_id and step_key")

        if self.policy == "retry":
            if self.id is None:
                raise ValueError("Retry policy requires an execution block id")
            if self.job_id is None or self.step_key is None:
                raise ValueError("Retry policy requires job_id and step_key")

        if self.policy == "reconcile" and (
            self.job_id is None
            or self.step_key is None
            or self.source_step_run_id is None
        ):
            raise ValueError(
                "Reconcile policy requires job_id, step_key and source_step_run_id"
            )

        return self
