"""Business Steps for the prepare_quote Workflow."""

from typing import Any

from pydantic import ValidationError

from backend_core.db.models import Property
from backend_core.schemas.booking import BookingRequest
from backend_core.schemas.booking_rules import PRICING_RULES_KEY, PricingRules, ServiceRules
from backend_core.schemas.workflow import StepResult
from backend_core.services.quote_service import QuoteService
from schemas import StepIdentity


def validate_request(inputs: dict[str, Any], identity: StepIdentity) -> StepResult:
    """Check the request against the linked Property and the Job's pinned policy."""
    try:
        request = BookingRequest.model_validate(inputs.get("booking_request"))
        rules = ServiceRules.model_validate(inputs.get("service_rules"))
    except ValidationError:
        # A malformed input is a known failure. Never persist customer data in an error.
        return StepResult(status="failed")

    location = inputs.get("property")
    if not isinstance(location, Property) or not location.country_code or not location.postcode:
        return StepResult(status="failed")

    outcome = rules.assess_request(request, country_code=location.country_code, postcode=location.postcode)
    return StepResult(status="completed", outcome=outcome)


def generate_quote(inputs: dict[str, Any], identity: StepIdentity, *, quotes: QuoteService) -> StepResult:
    """Publish only a reference to the committed draft."""
    try:
        request = BookingRequest.model_validate(inputs.get("booking_request"))
        rules = PricingRules.model_validate(inputs.get(PRICING_RULES_KEY))
    except ValidationError:
        return StepResult(status="failed")

    quote_id = quotes.generate_quote(
        ticket_id=identity.ticket_id, step_run_id=identity.step_run_id, operation_key=identity.operation_key,
        request=request, pricing_rules=rules,
    )
    if quote_id is None:
        return StepResult(status="failed")
    return StepResult(status="completed", outputs={"quote": {"entity": "Quote", "id": str(quote_id)}})
