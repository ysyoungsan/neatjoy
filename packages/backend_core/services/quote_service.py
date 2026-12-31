"""Create one draft for the initial, validated booking request."""

from collections.abc import Callable
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from backend_core.db.models import Quote
from backend_core.repositories.quote import QuoteRepository
from backend_core.schemas.booking import LegacyBookingRequest
from backend_core.schemas.booking_rules import PricingRules


class QuoteService:
    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    def generate_quote(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request: LegacyBookingRequest, pricing_rules: PricingRules,
    ) -> UUID | None:
        """Return the committed draft ID, or None for a known refusal to quote."""
        try:
            rate = pricing_rules.rate_for(request.service, request.bathroom_count)
        except LookupError:
            return None

        request_json = request.model_dump(mode="json")
        scope = {key: request_json[key] for key in ("frequency", "service", "bathroom_count", "condition_flags")}
        if rate.estimated_duration_minutes is not None:
            scope["estimated_duration_minutes"] = rate.estimated_duration_minutes

        # The operation key survives a crash between the Quote commit and Step finalisation.
        quote_id = uuid5(ticket_id, operation_key)
        draft = dict(
            id=quote_id, ticket_id=ticket_id, revision=1, status="draft", supersedes_quote_id=None,
            scope_json=scope, terms_json={}, expires_at=None, total_minor=rate.total_minor,
            currency=pricing_rules.currency,
        )
        with self._session_factory() as session, session.begin():
            quotes = QuoteRepository(session)
            if not quotes.lock_validated_booking(
                ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, request_json=request_json,
                pricing_json=pricing_rules.model_dump(mode="json", exclude_unset=True),
            ):
                return None
            existing = quotes.latest_quote(ticket_id)
            if existing is None:
                session.add(Quote(**draft))
            elif any(getattr(existing, field) != value for field, value in draft.items()):
                return None
        return quote_id
