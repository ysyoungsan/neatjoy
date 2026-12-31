"""Booking tools for a single Joy run. Only the saved assistant reply can commit edits."""

import re
from collections.abc import Callable
from functools import cached_property

from agents import FunctionTool, function_tool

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
from backend_core.services.pricing_service import PricingService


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
    def __init__(self, turn: PendingTurn, load_context: Callable[[], BookingContext]):
        self._turn = turn
        self._load_context = load_context
        self._progress: BookingProgress | None = None
        self._needs_correction = False

    def tools(self) -> list[FunctionTool]:
        return [
            function_tool(method, failure_error_function=None)
            for method in (self.list_services, self.get_booking_progress, self.update_booking_draft, self.estimate_price)
        ]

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
        whole, cents = divmod(price.total_minor, 100)
        return {"status": "estimate", "currency": price.currency, "amount": f"{whole}.{cents:02d}"}
