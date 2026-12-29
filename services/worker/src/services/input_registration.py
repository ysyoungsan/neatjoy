"""Default Workflow input sources for a Worker process."""

from collections.abc import Callable, Mapping
from functools import lru_cache, partial
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models import Approval, Customer, CustomerProperty, JobContext, JobOutput, Property, Ticket
from backend_core.repositories.step_input import context_items, output_reference, reserved_response
from backend_core.schemas.workflow import InputSource
from executors.step_executor import InputResolver, KeyedInputResolver, MISSING_INPUT
from schemas import StepExecutionContext
from services.input_resolvers import (
    ContextInputResolver, DatabaseInputResolver, JobContextBundle, OutputInputResolver,
    StateInputResolver, TicketInputResolver,
)


def build_input_resolvers(
    session_factory: Callable[[], Session],
    overrides: Mapping[InputSource, InputResolver] | None = None,
) -> dict[InputSource, InputResolver]:
    """Register resolvers without opening a session until a Step needs data."""
    def load_ticket(ticket_id: UUID) -> Ticket | None:
        with session_factory() as session:
            return session.get(Ticket, ticket_id)

    @lru_cache(maxsize=1)
    def load_context(attempt_id: UUID, context_id: UUID) -> JobContextBundle | None:
        # Reuse only this Attempt's pinned selection. Never cache a live Session.
        with session_factory() as session:
            selected = session.get(JobContext, context_id)
            if selected is None:
                return None
            return JobContextBundle(selected.id, selected.job_id, context_items(session, context_id))

    def context_input(key: str, context: StepExecutionContext):
        return ContextInputResolver(partial(load_context, context.job_attempt_id))(key, context)

    def database_input(key: str, context: StepExecutionContext):
        with session_factory() as session:
            resolver = DatabaseInputResolver(
                partial(session.get, Ticket), partial(session.get, CustomerProperty),
                partial(session.get, Customer), partial(session.get, Property),
            )
            return resolver(key, context)

    def file_input(value: dict, context: StepExecutionContext):
        raise ValueError("File inputs require an authorised storage resolver")

    def output_input(key: str, context: StepExecutionContext):
        with session_factory() as session:
            resolver = OutputInputResolver(
                partial(session.get, JobOutput),
                lambda entity, record_id, ctx: output_reference(session, ctx.state_data.ticket.id, entity, record_id),
                file_input,
            )
            return resolver(key, context)

    def wait_input(source: InputSource, key: str, context: StepExecutionContext):
        if context.wait_response_id is None:
            return MISSING_INPUT
        with session_factory() as session:
            response = reserved_response(
                session, context.state_data, context.job, context.wait_response_id, source,
            )
            if isinstance(response, Approval):
                return response.decision
            return (response.response_json or {}).get(key, MISSING_INPUT)

    resolvers: dict[InputSource, InputResolver] = {
        "state": KeyedInputResolver(("ticket_progress", "job_progress", "output_references"), StateInputResolver()),
        "ticket": KeyedInputResolver(("booking_request",), TicketInputResolver(load_ticket)),
        "context": context_input,
        "database": KeyedInputResolver(("customer", "property"), database_input),
        "output": output_input,
        "input_request": partial(wait_input, "input_request"),
        "approval": KeyedInputResolver(("decision",), partial(wait_input, "approval")),
    }
    for source, resolver in (overrides or {}).items():
        if source not in resolvers:
            raise ValueError(f"Unknown input source: {source}")
        if not callable(resolver):
            raise TypeError(f"Input resolver must be callable: {source}")
        resolvers[source] = resolver
    return resolvers
