
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol, TypeVar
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



class JobOutputRecord(Protocol):

    @property
    def id(self) -> UUID:
        ...

    @property
    def job_id(self) -> UUID:
        ...

    @property
    def key(self) -> str:
        ...

    @property
    def type(self) -> str:
        ...

    @property
    def value_json(self) -> Any:
        ...


class OutputInputResolver:
    """Resolves previously produced JobOutputs."""

    def __init__(
        self,
        load_job_output: Callable[
            [UUID], JobOutputRecord | None
        ],
        resolve_reference: Callable[
            [str, UUID, StepExecutionContext], Any
        ],
        resolve_file: Callable[
            [dict[str, Any], StepExecutionContext], Any
        ],
    ):
        self._load_job_output = load_job_output
        self._resolve_reference = resolve_reference
        self._resolve_file = resolve_file

    def __call__(
        self,
        key: str,
        context: StepExecutionContext,
    ) -> Any:

        output_id = context.state_data.outputs.get(key)

        if output_id is None:
            return MISSING_INPUT

        output = self._load_job_output(output_id)

        if output is None:
            raise LookupError(
                f"JobOutput not found: {output_id}"
            )

        if output.id != output_id:
            raise ValueError("JobOutput ID mismatch")

        if output.key != key:
            raise ValueError("JobOutput key mismatch")

        # Allow outputs from the current or earlier Jobs.
        job_ids = [
            job.id
            for job in context.state_data.jobs
        ]

        current_index = job_ids.index(context.job_id)

        if output.job_id not in job_ids[:current_index + 1]:
            raise ValueError(
                "JobOutput does not belong to current or earlier Job"
            )

        if output.type == "value":
            return deepcopy(output.value_json)

        if output.type == "reference":
            return self._resolve_reference_output(
                output,
                context,
            )

        if output.type == "file":
            return self._resolve_file_output(
                output,
                context,
            )

        raise ValueError(
            f"Unsupported JobOutput type: {output.type}"
        )

    def _resolve_reference_output(
        self,
        output: JobOutputRecord,
        context: StepExecutionContext,
    ) -> Any:

        value = output.value_json

        if not isinstance(value, dict):
            raise ValueError("Invalid reference output")

        entity = value.get("entity")
        record_id = value.get("id")

        if (
            not isinstance(entity, str)
            or not entity.strip()
            or not isinstance(record_id, str)
        ):
            raise ValueError("Invalid reference output")

        try:
            record_id = UUID(record_id)

        except ValueError as error:
            raise ValueError(
                "Invalid reference output ID"
            ) from error

        record = self._resolve_reference(
            entity,
            record_id,
            context,
        )

        if record is None or record is MISSING_INPUT:
            raise LookupError(
                f"Referenced record not found: {entity} {record_id}"
            )

        return record

    def _resolve_file_output(
        self,
        output: JobOutputRecord,
        context: StepExecutionContext,
    ) -> Any:

        value = output.value_json

        if not isinstance(value, dict) or not value:
            raise ValueError("Invalid file output")

        file = self._resolve_file(
            deepcopy(value),
            context,
        )

        if file is None or file is MISSING_INPUT:
            raise LookupError("Referenced file not found")

        return file



class StateInputResolver:
    """Resolves inputs from current logical State."""

    def __call__(
        self,
        key: str,
        context: StepExecutionContext,
    ) -> Any:

        if key == "ticket_progress":
            return context.state_data.ticket.model_dump(
                mode="json"
            )

        if key == "job_progress":
            return context.job.model_dump(
                mode="json"
            )

        if key == "output_references":
            return {
                key: str(output_id)
                for key, output_id
                in context.state_data.outputs.items()
            }

        raise ValueError(
            f"Unsupported state input key: {key}"
        )



class DatabaseRecord(Protocol):

    @property
    def id(self) -> UUID:
        ...


class DatabaseTicketRecord(DatabaseRecord, Protocol):

    @property
    def customer_property_id(self) -> UUID | None:
        ...


class CustomerPropertyRecord(DatabaseRecord, Protocol):

    @property
    def customer_id(self) -> UUID:
        ...

    @property
    def property_id(self) -> UUID:
        ...


RecordT = TypeVar(
    "RecordT",
    bound=DatabaseRecord,
)


class DatabaseInputResolver:
    """Resolves existing business records through Ticket relationships."""

    def __init__(
        self,
        load_ticket: Callable[
            [UUID], DatabaseTicketRecord | None
        ],
        load_customer_property: Callable[
            [UUID], CustomerPropertyRecord | None
        ],
        load_customer: Callable[
            [UUID], DatabaseRecord | None
        ],
        load_property: Callable[
            [UUID], DatabaseRecord | None
        ],
    ):
        self._load_ticket = load_ticket
        self._load_customer_property = load_customer_property
        self._load_customer = load_customer
        self._load_property = load_property

    def __call__(
        self,
        key: str,
        context: StepExecutionContext,
    ) -> Any:

        if key not in ("customer", "property"):
            raise ValueError(
                f"Unsupported database input key: {key}"
            )

        ticket = self._load_checked(
            "Ticket",
            context.state_data.ticket.id,
            self._load_ticket,
        )

        if ticket.customer_property_id is None:
            return MISSING_INPUT

        customer_property = self._load_checked(
            "CustomerProperty",
            ticket.customer_property_id,
            self._load_customer_property,
        )

        if key == "customer":
            return self._load_checked(
                "Customer",
                customer_property.customer_id,
                self._load_customer,
            )

        return self._load_checked(
            "Property",
            customer_property.property_id,
            self._load_property,
        )

    @staticmethod
    def _load_checked(
        entity: str,
        record_id: UUID,
        loader: Callable[[UUID], RecordT | None],
    ) -> RecordT:

        record = loader(record_id)

        if record is None:
            raise LookupError(
                f"{entity} not found: {record_id}"
            )

        if record.id != record_id:
            raise ValueError(
                f"{entity} ID mismatch"
            )

        return record

