"""Pinned Step recovery policy and configuration (Workflow schema v3)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


# Policies describe permitted recovery behaviour, not lifecycle statuses.
RecoveryPolicy = Literal["retry", "reconcile", "manual"]


# Independent categories of durably scheduled and authorised recovery.
RecoveryActionKind = Literal[
    "job_reclaim",
    "step_retry",
    "reconciliation",
]


class RecoveryConfig(BaseModel):
    """Limits on automatic recovery for one logical Step.

    The retry budget counts additional execution retries, not the original
    execution, normal business resumption, duplicate notifications, or
    reconciliation probes. Counters and due times must be persisted by the
    recovery service; this configuration does not track or consume them.

    Neither a policy nor an available budget alone authorises a replay.
    Ownership, prior business effects, and the pinned handler's safety must
    also be established. Reconciliation has a separate Worker-configured
    budget; max_retries and retry_delay_seconds apply to Step retries only.
    """

    # Match Contract's strict validation without importing workflow.py,
    # which itself imports RecoveryConfig. Keep pinned policy immutable.
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        revalidate_instances="always",
    )

    policy: RecoveryPolicy = "manual"

    max_retries: int = Field(
        default=0,
        ge=0,
        description="Maximum additional authorised Step executions",
    )

    retry_delay_seconds: int = Field(
        default=0,
        ge=0,
        description="Minimum configured delay before an execution retry",
    )

    @model_validator(mode="after")
    def validate_policy(self):
        if self.policy == "retry" and self.max_retries == 0:
            raise ValueError("Retry policy requires max_retries >= 1")

        if self.policy == "manual" and self.max_retries != 0:
            raise ValueError("Manual policy cannot allow automatic retries")

        if self.max_retries == 0 and self.retry_delay_seconds != 0:
            raise ValueError(
                "retry_delay_seconds must be zero when max_retries is zero"
            )

        return self
