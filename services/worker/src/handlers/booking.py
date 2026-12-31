"""Business Steps for the prepare_quote Workflow."""

from typing import Any

from pydantic import TypeAdapter, ValidationError

from backend_core.db.models import Approval, Customer, Property, Quote
from backend_core.schemas.booking import BookingRequest, LegacyBookingRequest, OWNER_APPROVAL_OUTPUT
from backend_core.schemas.booking_rules import (
    BOOKING_RULE_KEYS, PRICING_RULES_KEY, BookingConfiguration, BookingRules, PricingRules, ServiceRules,
)
from backend_core.schemas.workflow import StepResult
from backend_core.services.approval_service import ApprovalResult, ApprovalService
from backend_core.services.quote_service import QuoteService
from schemas import StepIdentity


BOOKING_REQUEST = TypeAdapter(BookingRequest | LegacyBookingRequest)


class _BookingHandler:
    @staticmethod
    def _configuration(request: BookingRequest, inputs: dict[str, Any]) -> BookingConfiguration:
        # The claim binds these three context inputs to the Ticket's confirmed IDs.
        rules = BookingRules.model_validate({key: inputs.get(key) for key in BOOKING_RULE_KEYS})
        return BookingConfiguration(rules=rules, item_ids=request.configuration.model_dump())


class ValidateRequestHandler(_BookingHandler):
    def __call__(self, inputs: dict[str, Any], identity: StepIdentity) -> StepResult:
        """Check the request against the linked Property and the Job's pinned policy."""
        location = inputs.get("property")
        if not isinstance(location, Property) or not location.country_code or not location.postcode:
            return StepResult(status="failed")
        try:
            request = BOOKING_REQUEST.validate_python(inputs.get("booking_request"))
            if isinstance(request, BookingRequest):
                rules = self._configuration(request, inputs)
            else:
                rules = ServiceRules.model_validate(inputs.get("service_rules"))
            outcome = rules.assess_request(request, country_code=location.country_code, postcode=location.postcode)
        except ValueError:
            # A malformed input is a known failure. Never persist customer data in an error.
            return StepResult(status="failed")
        return StepResult(status="completed", outcome=outcome)


class GenerateQuoteHandler(_BookingHandler):
    def __init__(self, quotes: QuoteService):
        self._quotes = quotes

    def __call__(self, inputs: dict[str, Any], identity: StepIdentity) -> StepResult:
        """Publish only a reference to the committed draft."""
        try:
            request = BOOKING_REQUEST.validate_python(inputs.get("booking_request"))
            if isinstance(request, BookingRequest):
                rules = self._configuration(request, inputs)
            else:
                rules = PricingRules.model_validate(inputs.get(PRICING_RULES_KEY))
        except ValidationError:
            return StepResult(status="failed")

        quote_id = self._quotes.generate_quote(
            ticket_id=identity.ticket_id, step_run_id=identity.step_run_id, operation_key=identity.operation_key,
            request=request, pricing_rules=rules,
        )
        if quote_id is None:
            return StepResult(status="failed")
        return StepResult(status="completed", outputs={"quote": {"entity": "Quote", "id": str(quote_id)}})


class _ApprovalHandler:
    def __init__(self, approvals: ApprovalService):
        self._approvals = approvals

    @staticmethod
    def _result(key: str, result: ApprovalResult | None) -> StepResult:
        if result is None:
            return StepResult(status="failed")
        outputs = {key: {"entity": "Approval", "id": str(result.id)}}
        if result.decision == "pending":
            return StepResult(status="waiting", outputs=outputs)
        return StepResult(status="completed", outcome=result.decision, outputs=outputs)


class RequestOwnerApprovalHandler(_ApprovalHandler):
    def __call__(self, inputs: dict[str, Any], identity: StepIdentity) -> StepResult:
        """Request manual assessment of the booking, separate from customer consent."""
        try:
            request = BOOKING_REQUEST.validate_python(inputs.get("booking_request"))
        except ValidationError:
            return StepResult(status="failed")
        approval = inputs.get(OWNER_APPROVAL_OUTPUT)
        if OWNER_APPROVAL_OUTPUT in inputs and (not isinstance(approval, Approval) or approval.id is None):
            return StepResult(status="failed")
        result = self._approvals.request_owner_approval(
            ticket_id=identity.ticket_id, step_run_id=identity.step_run_id, operation_key=identity.operation_key,
            request=request, approval_id=approval.id if approval else None,
        )
        return self._result(OWNER_APPROVAL_OUTPUT, result)


class RequestQuoteApprovalHandler(_ApprovalHandler):
    def __call__(self, inputs: dict[str, Any], identity: StepIdentity) -> StepResult:
        """Publish the request while waiting and reuse its reference on resumption."""
        quote = inputs.get("quote")
        customer = inputs.get("customer")
        approval = inputs.get("approval")
        if (not isinstance(quote, Quote) or not isinstance(customer, Customer)
                or ("approval" in inputs and (not isinstance(approval, Approval) or approval.id is None))):
            return StepResult(status="failed")

        result = self._approvals.request_quote_approval(
            ticket_id=identity.ticket_id, step_run_id=identity.step_run_id, operation_key=identity.operation_key,
            customer_id=customer.id, quote_id=quote.id, approval_id=approval.id if approval else None,
        )
        return self._result("approval", result)
