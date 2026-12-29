"""Shared lifecycle and handler-result vocabulary for NeatJoy."""

from typing import Literal


# Customer request lifecycle.
TicketStatus = Literal[
    "open",
    "in_progress",
    "closed",
]

TicketClosureReason = Literal[
    "completed",
    "declined",
    "cancelled",
    "unable_to_complete",
]


# Logical progress shared by Job and Step.
ProgressStatus = Literal[
    "idle",
    "running",
    "waiting",
    "completed",
    "failed",
]

JobStatus = ProgressStatus

StepStatus = Literal[ProgressStatus, "skipped"]


# Shared execution-history vocabulary for JobAttempt and StepRun.
# Failed describes abnormal execution, not a definitive business failure.
ExecutionStatus = Literal[
    "running",
    "completed",
    "yielded",
    "failed",
]


# Customer/owner approval decision.
ApprovalDecision = Literal["approved", "declined"]
ApprovalStatus = Literal["pending", ApprovalDecision]


# Handler result vocabulary (not execution-history status).
StepResultStatus = Literal[
    "completed",
    "waiting",
    "failed",
]
