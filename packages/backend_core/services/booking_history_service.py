"""Customer reads for submitted Tickets and issued Quotes."""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.quote import QuoteRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.approval import QuoteHistory, QuoteHistoryItem
from backend_core.schemas.conversation import PropertyOption
from backend_core.schemas.state import TicketProgress
from backend_core.schemas.ticket import CustomerTicketStatus


class BookingHistoryService:
    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    def ticket_status(self, ticket_id: UUID, *, customer_id: UUID) -> CustomerTicketStatus:
        with self._session_factory() as session:
            row = TicketRepository(session).customer_status(ticket_id, customer_id=customer_id)
            progress = None
            if row.state_at is not None:
                progress = TicketProgress.model_validate(row.progress)
                if progress.id != ticket_id or progress.type != row.type_key:
                    raise ValueError("State Ticket mismatch")
            return CustomerTicketStatus(
                ticket_id=ticket_id, property=PropertyOption.model_validate(row),
                submitted_at=row.submitted_at, updated_at=row.state_at or row.submitted_at,
                status=progress.status if progress else "submitted",
                closure_reason=progress.closure_reason if progress else None,
            )

    def quote_history(
        self, *, customer_id: UUID, limit: int, offset: int, ticket_id: UUID | None = None,
    ) -> QuoteHistory:
        with self._session_factory() as session:
            rows, next_offset = QuoteRepository(session).customer_history(
                customer_id=customer_id, ticket_id=ticket_id, limit=limit, offset=offset,
            )
            quotes = [
                QuoteHistoryItem.from_quote(
                    row.Quote, ticket_id=row.Quote.ticket_id, property=PropertyOption.model_validate(row),
                    created_at=row.Quote.created_at, status=row.Quote.status,
                    decision=row.decision, decided_at=row.decided_at,
                )
                for row in rows
            ]
            return QuoteHistory(quotes=quotes, next_offset=next_offset)
