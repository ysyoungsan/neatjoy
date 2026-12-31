"""Accept a confirmed booking in the caller's Ticket transaction."""

from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models import Ticket
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.customer import CustomerRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.services.ticket_service import TicketService


class BookingService:
    def __init__(self, session: Session):
        self._session = session

    def confirm_booking(
        self, *, customer_id: UUID, customer_property_id: UUID, draft: BookingDraft,
        ticket_type_key: str, request_key: str,
    ) -> Ticket:
        """Use the authenticated customer and backend-selected Ticket type and request key."""
        CustomerRepository(self._session).lock_customer_property(customer_id, customer_property_id)
        # A retry after publication must still compare against the original confirmed request.
        original = TicketRepository(self._session).request_data(request_key, customer_property_id=customer_property_id)
        item_ids = None if original is None else BookingRequest.model_validate(original).configuration.model_dump()
        configuration = ContextItemRepository(self._session).get_booking_rules(item_ids)
        request = BookingRequest.from_draft(draft, configuration)
        return TicketService(self._session).create_ticket(
            ticket_type_key=ticket_type_key, request_key=request_key, customer_property_id=customer_property_id,
            request_json=request.model_dump(mode="json"),
        )
