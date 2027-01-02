"""Coordinate one Ticket lifecycle using short, independent transactions."""

from collections.abc import Callable
from uuid import UUID

from backend_core.repositories.job_discovery import TicketDiscoveryPage
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.workflow import StepType
from managers.job_flow_manager import JobFlowManager
from schemas import TicketResult


class TicketFlowManager:
    """Own Ticket initialisation and closure. JobFlowManager owns each JobAttempt."""

    def __init__(self, job_manager: JobFlowManager):
        self._jobs = job_manager

    def discover_tickets(self, *, limit: int, after_ticket_id: UUID | None = None) -> TicketDiscoveryPage:
        with self._jobs.discovery() as repository:
            return repository.discover_tickets(limit=limit, after_ticket_id=after_ticket_id)

    def run_ticket(
        self, ticket_id: UUID, *, should_stop: Callable[[], bool] | None = None,
        expected_wait: tuple[StepType, UUID] | None = None,
    ) -> TicketResult:
        """Recheck the Ticket by ID, even when a discovery page supplied it."""
        if should_stop is not None and should_stop():
            return TicketResult(ticket_id=ticket_id, disposition="no_work")

        result = self._run_flow(ticket_id, should_stop, expected_wait)
        if result.disposition == "initialise":
            with self._jobs.session_factory() as session, session.begin():
                TicketRepository(session, messaging=self._jobs.messaging).initialise_ticket(ticket_id)
            # A fresh Flow sees the committed plan and any intervening claim or block.
            result = self._run_flow(ticket_id, should_stop)
            if result.disposition == "initialise":
                raise ValueError("Ticket still requires initialisation after commit")

        if result.disposition != "finalise":
            return result

        with self._jobs.session_factory() as session, session.begin():
            closed = TicketRepository(
                session, verify_reconciliation=self._jobs.verify_reconciliation, messaging=self._jobs.messaging,
            ).finalise_ticket(
                ticket_id, expected_state_version=result.state_version, closure_reason=result.closure_reason,
            )
            version = closed.version
        return TicketResult(
            ticket_id=ticket_id, disposition="closed", state_version=version, closure_reason=result.closure_reason,
        )

    def _run_flow(
        self, ticket_id: UUID, should_stop: Callable[[], bool] | None,
        expected_wait: tuple[StepType, UUID] | None = None,
    ) -> TicketResult:
        from flows.ticket_flow import TicketFlow

        result = TicketFlow(ticket_id, self._jobs, should_stop=should_stop, expected_wait=expected_wait).kickoff()
        if (not isinstance(result, TicketResult) or result.ticket_id != ticket_id
                or result.disposition == "closed"):
            raise ValueError("Expected a routing result for the requested Ticket")
        return result
