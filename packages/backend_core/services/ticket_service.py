"""Shared entry point for creating Tickets, including system requests."""

from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models.ticket import Ticket
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.ticket import TicketRequest


class TicketService:
    """Use inside the caller's transaction, after authorising the business request.

    Callers supply a scoped request key and trusted references. Never let a
    client select an internal Ticket type or pass arbitrary database IDs.
    """

    def __init__(self, session: Session):
        self._tickets = TicketRepository(session)

    def create_ticket(
        self, *, ticket_type_key: str, request_key: str, request_json: dict,
        **references: UUID | None,
    ) -> Ticket:
        request = TicketRequest(
            ticket_type_key=ticket_type_key, request_key=request_key,
            request_json=request_json, **references,
        )
        # Replays keep their original version, even after a type is retired.
        existing = self._tickets.find_request(request)
        if existing is not None:
            return existing
        ticket_type_id = self._tickets.active_type_id(request.ticket_type_key)
        return self._tickets.insert_ticket(request, ticket_type_id)
