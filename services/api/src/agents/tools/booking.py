"""Booking tools for a single Joy run. Only the saved assistant reply can commit edits."""

import re
from collections.abc import Callable
from functools import cached_property
from typing import Annotated
from uuid import UUID

from agents import FunctionTool, function_tool
from pydantic import Field

from backend_core.schemas.approval import QuoteHistoryItem
from backend_core.schemas.assessment import BathroomAssessment, BathroomIndex
from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.schemas.booking_draft import (
    BookingDraftChange, BookingProgress, ChangeOperation, ChangeScope,
)
from backend_core.schemas.conversation import PendingTurn
from backend_core.schemas.property import Postcode
from backend_core.schemas.rules import MISSING, RuleValue
from backend_core.schemas.workflow import Contract, Key
from backend_core.services.booking_draft_service import BookingContext
from backend_core.services.booking_history_service import BookingHistoryService
from backend_core.services.pricing_service import PricingService


HistoryOffset = Annotated[int, Field(ge=0, le=2**31 - 1)]


class BookingHistoryTools:
    """Read only the verified customer's records. References last for one Joy run."""

    def __init__(
        self, customer_id: UUID, conversation_id: UUID, *, service: BookingHistoryService,
        ticket_type_key: str, page_size: int,
    ):
        self._customer_id = customer_id
        self._conversation_id = conversation_id
        self._service = service
        self._ticket_type_key = ticket_type_key
        self._page_size = page_size
        self._booking_numbers: dict[UUID, int] = {}

    def _booking_number(self, ticket_id: UUID) -> int:
        return self._booking_numbers.setdefault(ticket_id, len(self._booking_numbers) + 1)

    def get_booking_status(self, this_conversation_only: bool, offset: HistoryOffset) -> dict:
        """List submitted requests newest first. Use offset 0 initially, then next_offset for older requests."""
        records, next_offset = self._service.booking_statuses(
            customer_id=self._customer_id, ticket_type_key=self._ticket_type_key,
            conversation_id=self._conversation_id if this_conversation_only else None,
            limit=self._page_size, offset=offset,
        )
        bookings = []
        for record in records:
            bookings.append({
                "booking_number": self._booking_number(record.ticket_id), "suburb": record.property.suburb,
                "submitted_at": record.submitted_at.isoformat(), "updated_at": record.updated_at.isoformat(),
                "status": record.status, "closure_reason": record.closure_reason,
            })
        return {"bookings": bookings, "next_offset": next_offset}

    def get_quote_history(self, booking_number: int | None, offset: HistoryOffset) -> dict:
        """Read issued quotes. Use a booking_number from get_booking_status or null for all. Start at offset 0."""
        ticket_id = None
        if booking_number is not None:
            ticket_id = next(
                (key for key, number in self._booking_numbers.items() if number == booking_number), None,
            )
            if ticket_id is None:
                return {"status": "unknown_booking"}
        page = self._service.quote_history(
            customer_id=self._customer_id, ticket_id=ticket_id, limit=self._page_size, offset=offset,
        )
        return {"quotes": [self._quote(item) for item in page.quotes], "next_offset": page.next_offset}

    def _quote(self, item: QuoteHistoryItem) -> dict:
        # Only send public scope fields. Terms, internal IDs and exact addresses stay on the website.
        details = item.model_dump(mode="json", include={
            "revision", "created_at", "status", "decision", "decided_at", "currency", "expires_at",
        })
        details["booking_number"] = self._booking_number(item.ticket_id)
        details["amount"] = BookingTools.format_amount(item.total_minor)
        details["suburb"] = item.property.suburb
        details["scope"] = {key: item.scope[key] for key in (
            "service", "frequency", "bathroom_count", "inclusions", "exclusions", "estimated_duration_minutes",
        ) if key in item.scope}
        return details


class BookingEdit(Contract):
    """Strict tool input uses null for fields omitted in the shared change contract."""

    operation: ChangeOperation
    scope: ChangeScope
    key: Key | None
    bathroom_index: BathroomIndex | None
    value: RuleValue | None

    def as_change(self) -> BookingDraftChange:
        data = self.model_dump(exclude_none=True)
        if self.scope == "bathroom" and self.key is None and self.operation == "set":
            if self.value is not None and not isinstance(self.value, str):
                raise ValueError("A bathroom label must be text")
            data["value"] = BathroomAssessment(label=self.value if self.value is not None else MISSING, answers={})
        return BookingDraftChange.model_validate(data)


class BookingTools:
    def __init__(
        self, turn: PendingTurn, load_context: Callable[[], BookingContext], *, history: BookingHistoryTools | None = None,
    ):
        self._turn = turn
        self._load_context = load_context
        self._history = history
        self._progress: BookingProgress | None = None
        self._needs_correction = False

    def tools(self) -> list[FunctionTool]:
        methods = [self.list_services, self.get_booking_progress, self.update_booking_draft, self.estimate_price]
        if self._history is not None:
            methods.extend([self._history.get_booking_status, self._history.get_quote_history])
        return [function_tool(method, failure_error_function=None) for method in methods]

    @cached_property
    def _context(self) -> BookingContext | None:
        try:
            return self._load_context()
        except LookupError:
            return None  # The three rule sets have not been published together yet.

    def list_services(self) -> dict:
        """Get approved service descriptions, inclusions, exclusions and frequency choices."""
        if self._context is None:
            return {"status": "unavailable"}
        rules = self._context.configuration.rules.service_rules
        offered = {key for service in rules.services for key in service.frequencies}
        return {
            "services": [
                service.model_dump(include={"key", "name", "description", "inclusions", "exclusions", "frequencies"})
                for service in rules.services
            ],
            "frequencies": [frequency.model_dump() for frequency in rules.frequencies if frequency.key in offered],
        }

    @property
    def expected_revision(self) -> int | None:
        """A reply based on a draft must still match it at commit, even for a read-only estimate."""
        return self._turn.booking_revision if self._progress is not None else None

    @property
    def ready_for_review(self) -> bool:
        """Only offer review after checking the latest draft in this turn."""
        return not self._needs_correction and self._progress is not None and self._progress.ready_for_confirmation

    def _current_progress(self, context: BookingContext) -> BookingProgress:
        if self._progress is None:
            self._progress = context.evaluate(self._turn.booking_draft or BookingDraft(), self._turn.booking_revision)
        return self._progress

    def get_booking_progress(self) -> dict:
        """Read current selections and preferences, missing details and applicable unanswered questions."""
        if self._context is None:
            return {"status": "unavailable"}
        try:
            progress = self._current_progress(self._context)
        except ValueError:
            return {"status": "needs_correction"}
        result = progress.model_dump(mode="json", include={
            "missing_fields", "missing_bathrooms", "questions", "assessment_complete",
            "draft_complete", "ready_for_confirmation",
        })
        result["draft"] = progress.draft.model_dump(
            mode="json", include={"service", "frequency", "bathroom_count", "preferred_date", "preferred_time"},
        )
        result["has_access_notes"] = progress.draft.access_notes is not MISSING
        result["property_selected"] = self._context.location is not None
        return result

    def update_booking_draft(self, changes: list[BookingEdit]) -> dict:
        """Stage one batch of explicit customer edits and return updated progress. No reservation or quote."""
        if self._context is None:
            return {"status": "unavailable"}
        try:
            batch = [edit.as_change() for edit in changes]
            self._progress = self._turn.stage_booking_changes(batch, context=self._context)
        except ValueError:
            self._needs_correction = True
            return {"status": "invalid_changes"}
        self._needs_correction = False
        return self.get_booking_progress()

    def _visitor_supplied(self, postcode: str) -> bool:
        pattern = re.compile(rf"\b{re.escape(postcode)}\b")
        return any(pattern.search(message.text) for message in self._turn.history if message.role == "customer")

    def estimate_price(self, postcode: Postcode | None) -> dict:
        """Get an indicative price for the current draft. Use a visitor-supplied postcode or null."""
        context = self._context
        if context is None:
            return {"status": "unavailable"}
        if self._needs_correction:
            return {"status": "needs_correction"}
        try:
            progress = self._current_progress(context)
            if not progress.draft_complete:
                return {"status": "incomplete"}
            configuration = context.configuration
            if context.location:
                country, postcode = context.location
            elif postcode and self._visitor_supplied(postcode):
                country = configuration.rules.service_rules.service_area.country_code
            else:
                return {"status": "postcode_required"}
            request = BookingRequest.from_draft(progress.draft, configuration)
            outcome = configuration.assess_request(request, country_code=country, postcode=postcode)
            if outcome != "valid":
                return {"status": outcome}
            price = PricingService(configuration).calculate(request)
        except (LookupError, ValueError):
            return {"status": "unavailable"}
        return {"status": "estimate", "currency": price.currency, "amount": self.format_amount(price.total_minor)}

    @staticmethod
    def format_amount(total_minor: int) -> str:
        whole, cents = divmod(total_minor, 100)
        return f"{whole}.{cents:02d}"
