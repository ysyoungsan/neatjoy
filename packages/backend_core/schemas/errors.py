"""Shared diagnostic contract for JobAttempt.error_json and StepRun.error_json."""

from typing import Annotated

from pydantic import StringConstraints

from .workflow import Contract


# Stable, machine-readable error identifiers. The vocabulary is extensible:
# adding a diagnostic code does not require adding an execution status.
ErrorCode = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$",
        max_length=100,
    ),
]

ErrorMessage = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=2000,
    ),
]


class ErrorData(Contract):
    """Diagnostic information for an abnormal execution ending.

    Store model_dump(mode="json") in the existing error_json column.
    This contract describes the execution error, not the business outcome.
    A code or message alone must never authorise a retry. Recovery must
    evaluate the pinned policy and evidence of any prior business effects.

    Callers must supply a safe summary, not raw exception dumps, secrets,
    or sensitive customer data. Historical error_json values are not
    automatically migrated or validated by introducing this contract.
    """

    code: ErrorCode
    message: ErrorMessage
