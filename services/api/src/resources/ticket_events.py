"""Authenticated Ticket updates for a customer or an active business owner."""

from http import HTTPStatus
from time import time

from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.authentication import AccountAccess
from flask import Blueprint, Response, abort, current_app, request

from src.access import Access
from src.requests import ApiRequest
from src.services.ticket_event_service import TicketEventService


blp = Blueprint("ticket_events", __name__)


class TicketEventResource:
    @staticmethod
    @blp.get("/events/customer")
    @Access.customer_stream_required
    def customer_events(*, access: AccountAccess) -> Response:
        return TicketEventResource._stream(TicketRecipient("customer", access.id), access.expires_at)

    @staticmethod
    @blp.get("/events/owner")
    @Access.business_owner_stream_required
    def owner_events(*, access: AccountAccess) -> Response:
        return TicketEventResource._stream(TicketRecipient("owner", access.id), access.expires_at)

    @staticmethod
    def _stream(recipient: TicketRecipient, expires_at: int) -> Response:
        ApiRequest.require_no_body()
        if request.args:
            abort(HTTPStatus.BAD_REQUEST)
        if "Accept" in request.headers and not request.accept_mimetypes["text/event-stream"]:
            abort(HTTPStatus.NOT_ACCEPTABLE)
        if expires_at <= time():
            abort(HTTPStatus.UNAUTHORIZED)
        events: TicketEventService | None = current_app.extensions.get("ticket_event_service")
        if events is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)

        # Only the verified recipient and expiry outlive the HTTP request context.
        return Response(
            events.subscribe(recipient, expires_at=expires_at),
            mimetype="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )
