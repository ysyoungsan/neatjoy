"""Default Workflow input sources for a Worker process."""

from collections.abc import Callable, Mapping
from functools import lru_cache, partial
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models import Approval, Customer, CustomerProperty, JobContext, JobOutput, Property, Ticket
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.workflow import InputSource
from executors.step_executor import InputResolver, KeyedInputResolver, MISSING_INPUT
from schemas import StepExecutionContext
from services.input_resolvers import (
    ContextInputResolver, DatabaseInputResolver, JobContextBundle, OutputInputResolver,
    StateInputResolver, TicketInputResolver,
)


class InputResolverFactory:
    """Bind the Worker input sources without opening a database session."""

    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory
        self._cached_context = lru_cache(maxsize=1)(self._load_context)

    def _load_ticket(self, ticket_id: UUID) -> Ticket | None:
        with self._session_factory() as session:
            return session.get(Ticket, ticket_id)

    def _load_context(self, attempt_id: UUID, context_id: UUID) -> JobContextBundle | None:
        # Reuse only this Attempt's pinned selection. Never cache a live Session.
        with self._session_factory() as session:
            selected = session.get(JobContext, context_id)
            if selected is None:
                return None
            items = StepInputRepository(session).context_items(context_id)
            return JobContextBundle(selected.id, selected.job_id, items)

    def _context_input(self, key: str, context: StepExecutionContext):
        return ContextInputResolver(partial(self._cached_context, context.job_attempt_id))(key, context)

    def _database_input(self, key: str, context: StepExecutionContext):
        with self._session_factory() as session:
            resolver = DatabaseInputResolver(
                partial(session.get, Ticket), partial(session.get, CustomerProperty),
                partial(session.get, Customer), partial(session.get, Property),
            )
            return resolver(key, context)

    @staticmethod
    def _file_input(value: dict, context: StepExecutionContext):
        raise ValueError("File inputs require an authorised storage resolver")

    def _output_input(self, key: str, context: StepExecutionContext):
        with self._session_factory() as session:
            repository = StepInputRepository(session)
            resolver = OutputInputResolver(
                partial(session.get, JobOutput),
                lambda entity, record_id, ctx: repository.output_reference(ctx.state_data.ticket.id, entity, record_id),
                self._file_input,
            )
            return resolver(key, context)

    def _wait_input(self, source: InputSource, key: str, context: StepExecutionContext):
        if context.wait_response_id is None:
            return MISSING_INPUT
        with self._session_factory() as session:
            response = StepInputRepository(session).reserved_response(
                context.state_data, context.job, context.wait_response_id, source,
            )
            if isinstance(response, Approval):
                return response.decision
            return (response.response_json or {}).get(key, MISSING_INPUT)

    def build(
        self, overrides: Mapping[InputSource, InputResolver] | None = None,
    ) -> dict[InputSource, InputResolver]:
        resolvers: dict[InputSource, InputResolver] = {
            "state": KeyedInputResolver(("ticket_progress", "job_progress", "output_references"), StateInputResolver()),
            "ticket": KeyedInputResolver(("booking_request",), TicketInputResolver(self._load_ticket)),
            "context": self._context_input,
            "database": KeyedInputResolver(("customer", "property"), self._database_input),
            "output": self._output_input,
            "input_request": partial(self._wait_input, "input_request"),
            "approval": KeyedInputResolver(("decision",), partial(self._wait_input, "approval")),
        }
        for source, resolver in (overrides or {}).items():
            if source not in resolvers:
                raise ValueError(f"Unknown input source: {source}")
            if not callable(resolver):
                raise TypeError(f"Input resolver must be callable: {source}")
            resolvers[source] = resolver
        return resolvers
