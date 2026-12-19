from typing import Literal

from backend_core.schemas.workflow import Contract
from backend_core.schemas.state import JobProgress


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