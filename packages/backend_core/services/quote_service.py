"""Create one draft for the initial, validated booking request."""

from collections.abc import Callable
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from backend_core.db.models import Quote
from backend_core.repositories.quote import QuoteRepository
from backend_core.schemas.booking import BookingRequest, LegacyBookingRequest
from backend_core.schemas.booking_rules import BookingConfiguration, PricingRules
from backend_core.schemas.rules import MISSING
from backend_core.services.pricing_service import PricingService


class QuoteService:
    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    def generate_quote(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request: BookingRequest | LegacyBookingRequest, pricing_rules: BookingConfiguration | PricingRules,
    ) -> UUID | None:
        """Return the committed draft ID, or None for a known refusal to quote."""
        request_json = request.model_dump(mode="json")
        scope = {"frequency": request.frequency, "service": request.service, "bathroom_count": request.bathroom_count}
        try:
            if isinstance(request, BookingRequest) and isinstance(pricing_rules, BookingConfiguration):
                price = PricingService(pricing_rules).calculate(request)
                currency = price.currency
                service = pricing_rules.rules.service_rules.get_service(request.service)
                scope.update(inclusions=service.inclusions, exclusions=service.exclusions)
            elif isinstance(request, LegacyBookingRequest) and isinstance(pricing_rules, PricingRules):
                price = pricing_rules.rate_for(request.service, request.bathroom_count)
                currency = pricing_rules.currency
                scope["condition_flags"] = request.condition_flags
            else:
                return None
        except (LookupError, ValueError):
            return None
        if price.estimated_duration_minutes is not MISSING and price.estimated_duration_minutes is not None:
            scope["estimated_duration_minutes"] = price.estimated_duration_minutes

        # The operation key survives a crash between the Quote commit and Step finalisation.
        quote_id = uuid5(ticket_id, operation_key)
        draft = dict(
            id=quote_id, ticket_id=ticket_id, revision=1, status="draft", supersedes_quote_id=None,
            scope_json=scope, terms_json={}, expires_at=None, total_minor=price.total_minor, currency=currency,
        )
        with self._session_factory() as session, session.begin():
            quotes = QuoteRepository(session)
            if not quotes.lock_validated_booking(
                ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, request_json=request_json,
                pricing_rules=pricing_rules,
            ):
                return None
            existing = quotes.latest_quote(ticket_id)
            if existing is None:
                session.add(Quote(**draft))
            elif any(getattr(existing, field) != value for field, value in draft.items()):
                return None
        return quote_id
