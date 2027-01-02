from http import HTTPStatus
from uuid import UUID

from backend_core.repositories.approval import ApprovalConflict, ApprovalNotFound
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.statuses import ApprovalDecision
from backend_core.services.approval_service import ApprovalResult, ApprovalService
from flask import Blueprint, Response, abort, current_app, request
from pydantic import ValidationError

from src.access import Access
from src.requests import ApiRequest
from src.responses import ApiResponse
from src.schemas import ApprovalDecisionRequest, ApprovalDecisionResult

blp = Blueprint("approvals", __name__)


class ApprovalResource:
    """Show actionable requests and record decisions for the Worker to apply."""

    @staticmethod
    def _service() -> ApprovalService:
        service = current_app.extensions.get("approval_service")
        if service is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        return service

    @staticmethod
    def _decision() -> ApprovalDecision:
        if request.args:
            abort(HTTPStatus.BAD_REQUEST)
        if not request.is_json:
            abort(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        request.max_content_length = current_app.config["APPROVAL_MAX_REQUEST_BYTES"]
        try:
            return ApprovalDecisionRequest.model_validate_json(request.get_data()).decision
        except ValidationError:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    def _result(result: ApprovalResult, actor: TicketRecipient) -> Response:
        # ApprovalService has committed both the decision and the Worker's message.
        if result.new_decision:
            try:
                current_app.extensions["ticket_event_service"].sync_after_decision(actor)
            except Exception as error:
                current_app.logger.warning("Approval sync failed (%s)", type(error).__name__)
        return ApiResponse.json(ApprovalDecisionResult(approval_id=result.id, decision=result.decision))

    @staticmethod
    @blp.get("/owner-reviews/pending")
    @Access.business_owner_required
    def pending_owner_reviews(*, business_owner_id: UUID) -> Response:
        pending = ApprovalResource._service().pending_owner_reviews(
            owner_id=business_owner_id, **ApiRequest.ticket_page(),
        )
        return ApiResponse.json(pending)

    @staticmethod
    @blp.get("/quotes/pending")
    @Access.customer_required
    def pending_quotes(*, customer_id: UUID) -> Response:
        pending = ApprovalResource._service().pending_quotes(
            customer_id=customer_id, **ApiRequest.ticket_page(),
        )
        return ApiResponse.json(pending)

    @staticmethod
    @blp.post("/tickets/<uuid:ticket_id>/owner-reviews/<uuid:approval_id>/decision")
    @Access.business_owner_required
    def owner_review(ticket_id: UUID, approval_id: UUID, *, business_owner_id: UUID) -> Response:
        result = ApprovalResource._service().record_owner_decision(
            ticket_id=ticket_id, approval_id=approval_id, owner_id=business_owner_id,
            verify_owner=BusinessOwnerRepository.can_review_ticket, decision=ApprovalResource._decision(),
        )
        return ApprovalResource._result(result, TicketRecipient("owner", business_owner_id))

    @staticmethod
    @blp.post("/tickets/<uuid:ticket_id>/quotes/<uuid:quote_id>/approvals/<uuid:approval_id>/decision")
    @Access.customer_required
    def quote_approval(ticket_id: UUID, quote_id: UUID, approval_id: UUID, *, customer_id: UUID) -> Response:
        result = ApprovalResource._service().record_quote_decision(
            ticket_id=ticket_id, approval_id=approval_id, quote_id=quote_id,
            customer_id=customer_id, decision=ApprovalResource._decision(),
        )
        return ApprovalResource._result(result, TicketRecipient("customer", customer_id))

    @staticmethod
    @blp.errorhandler(PermissionError)
    @blp.errorhandler(ApprovalNotFound)
    def inaccessible_approval(error: Exception) -> Response:
        return ApiResponse.error(HTTPStatus.NOT_FOUND)

    @staticmethod
    @blp.errorhandler(ApprovalConflict)
    def conflicting_decision(error: ApprovalConflict) -> Response:
        return ApiResponse.error(HTTPStatus.CONFLICT)
