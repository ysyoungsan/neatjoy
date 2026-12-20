
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol
from uuid import UUID

from executors.step_executor import MISSING_INPUT
from schemas import StepExecutionContext
from dataclasses import dataclass


class TicketRecord(Protocol):

    @property
    def request_json(self) -> dict[str, Any] | None:
        ...


class TicketInputResolver:
    """Resolves inputs from the current Ticket."""

    def __init__(
        self,
        load_ticket: Callable[[UUID], TicketRecord | None],
    ):
        self._load_ticket = load_ticket

    def __call__(
        self,
        key: str,
        context: StepExecutionContext,
    ) -> Any:

        if key != "booking_request":
            raise ValueError(
                f"Unsupported ticket input key: {key}"
            )

        ticket_id = context.state_data.ticket.id

        ticket = self._load_ticket(ticket_id)

        if ticket is None:
            raise LookupError(
                f"Ticket not found: {ticket_id}"
            )

        value = ticket.request_json

        if value is None:
            return MISSING_INPUT

        if not isinstance(value, dict):
            raise TypeError(
                "Ticket.request_json must be a dictionary"
            )

        return deepcopy(value)



class ContextItemRecord(Protocol):

    @property
    def key(self) -> str:
        ...

    @property
    def content_json(self) -> Any:
        ...



@dataclass(frozen=True)
class JobContextBundle:
    """Selected context items belonging to a Job."""

    id: UUID
    job_id: UUID
    items: tuple[ContextItemRecord, ...]


class ContextInputResolver:
    """Resolves inputs from the selected JobContext."""

    def __init__(
        self,
        load_job_context: Callable[
            [UUID], JobContextBundle | None
        ],
    ):
        self._load_job_context = load_job_context

    def __call__(
        self,
        key: str,
        context: StepExecutionContext,
    ) -> Any:

        job_context_id = context.job.job_context_id

        if job_context_id is None:
            return MISSING_INPUT

        bundle = self._load_job_context(
            job_context_id
        )

        if bundle is None:
            raise LookupError(
                f"JobContext not found: {job_context_id}"
            )

        if bundle.id != job_context_id:
            raise ValueError(
                "JobContext ID mismatch"
            )

        if bundle.job_id != context.job_id:
            raise ValueError(
                "JobContext belongs to another Job"
            )

        matches = [
            item
            for item in bundle.items
            if item.key == key
        ]

        if not matches:
            return MISSING_INPUT

        if len(matches) > 1:
            raise ValueError(
                f"Duplicate context input key: {key}"
            )

        return deepcopy(
            matches[0].content_json
        )
