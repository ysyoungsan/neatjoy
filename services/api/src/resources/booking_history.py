from http import HTTPStatus
from uuid import UUID

from backend_core.services.booking_history_service import BookingHistoryService
from flask import Blueprint, Response, abort, current_app, request

from src.access import Access
from src.requests import ApiRequest
from src.responses import ApiResponse

blp = Blueprint("booking_history", __name__)


class BookingHistoryResource:
    @staticmethod
    def _service() -> BookingHistoryService:
        service = current_app.extensions.get("booking_history_service")
        if service is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        return service

    @staticmethod
    @blp.get("/tickets/<uuid:ticket_id>/status")
    @Access.customer_required
    def ticket_status(ticket_id: UUID, *, customer_id: UUID) -> Response:
        ApiRequest.require_no_body()
        if request.args:
            abort(HTTPStatus.BAD_REQUEST)
        status = BookingHistoryResource._service().ticket_status(ticket_id, customer_id=customer_id)
        return ApiResponse.json(status)

    @staticmethod
    @blp.get("/quotes/history")
    @Access.customer_required
    def quote_history(*, customer_id: UUID) -> Response:
        history = BookingHistoryResource._service().quote_history(customer_id=customer_id, **ApiRequest.ticket_page())
        return ApiResponse.json(history)

    @staticmethod
    @blp.errorhandler(PermissionError)
    def inaccessible_ticket(error: PermissionError) -> Response:
        return ApiResponse.error(HTTPStatus.NOT_FOUND)
