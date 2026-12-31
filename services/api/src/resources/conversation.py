from http import HTTPStatus
from typing import TypeVar
from uuid import UUID

from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed
from backend_core.repositories.customer import PropertyRegistrationConflict
from backend_core.repositories.message import MessageConflict
from backend_core.repositories.ticket import InactiveTicketType
from backend_core.schemas.conversation import (
    BookingConfirmation, BookingReceipt, BookingReview, ConversationTurn,
    PropertyOptions, PropertyRegistrationResult, PropertySelection,
)
from backend_core.services.booking_service import BookingUnavailable
from backend_core.services.conversation_service import ConversationService
from flask import Blueprint, Response, abort, current_app, g, request
from pydantic import BaseModel, ValidationError

from src.access import Access
from src.responses import ApiResponse
from src.schemas import (
    ConversationList, ConversationQuery, HistoryQuery, MessageSubmission, PageQuery,
    PropertyRegistrationRequest, PropertySelectionRequest,
)

blp = Blueprint("conversations", __name__, url_prefix="/conversations")
RequestBody = TypeVar("RequestBody", bound=BaseModel)


class ConversationResource:
    """Scope every conversation operation to one verified customer or guest."""

    @staticmethod
    @blp.before_request
    def prepare_request() -> None:
        if request.method == "OPTIONS":
            return

        request.max_content_length = current_app.config["CONVERSATION_MAX_REQUEST_BYTES"]
        if request.method == "POST" and request.args:
            abort(HTTPStatus.BAD_REQUEST)

        service: ConversationService | None = current_app.extensions.get("conversation_service")
        if service is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        g.conversations = service

    @staticmethod
    def _require_empty_body() -> None:
        if request.get_data() and request.get_json() != {}:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    def _body(schema: type[RequestBody]) -> RequestBody:
        if not request.is_json:
            abort(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            return schema.model_validate_json(request.get_data())
        except ValidationError:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    def _page(query: type[PageQuery]) -> dict[str, int]:
        for _, values in request.args.lists():
            if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
                abort(HTTPStatus.BAD_REQUEST)
        try:
            return query.model_validate(request.args).model_dump()
        except ValidationError:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    @blp.post("")
    @Access.guest_or_customer_required
    def create_conversation(**owner: UUID) -> Response:
        ConversationResource._require_empty_body()
        conversation = g.conversations.create_conversation(**owner)
        return ApiResponse.json(conversation, HTTPStatus.CREATED)

    @staticmethod
    @blp.get("")
    @Access.guest_or_customer_required
    def list_conversations(**owner: UUID) -> Response:
        page = ConversationResource._page(ConversationQuery)
        conversations = g.conversations.list_conversations(**owner, **page)
        return ApiResponse.json(ConversationList(conversations=conversations))

    @staticmethod
    @blp.get("/<uuid:conversation_id>/properties")
    @Access.customer_required
    def list_properties(conversation_id: UUID, *, customer_id: UUID) -> Response:
        page = ConversationResource._page(ConversationQuery)
        options = g.conversations.list_properties(conversation_id, customer_id=customer_id, **page)
        return ApiResponse.json(PropertyOptions.model_validate(options))

    @staticmethod
    @blp.post("/<uuid:conversation_id>/properties")
    @Access.customer_required
    def register_property(conversation_id: UUID, *, customer_id: UUID) -> Response:
        registration = ConversationResource._body(PropertyRegistrationRequest)
        result = g.conversations.register_property(
            conversation_id, customer_id=customer_id, details=registration.property,
            booking_revision=registration.booking_revision,
        )
        return ApiResponse.json(PropertyRegistrationResult.model_validate(result))

    @staticmethod
    @blp.post("/<uuid:conversation_id>/properties/select")
    @Access.customer_required
    def select_property(conversation_id: UUID, *, customer_id: UUID) -> Response:
        selection = ConversationResource._body(PropertySelectionRequest)
        result = g.conversations.select_property(conversation_id, customer_id=customer_id, **selection.model_dump())
        return ApiResponse.json(PropertySelection.model_validate(result))

    @staticmethod
    @blp.get("/<uuid:conversation_id>/booking/review")
    @Access.customer_required
    def review_booking(conversation_id: UUID, *, customer_id: UUID) -> Response:
        if request.args or request.get_data():
            abort(HTTPStatus.BAD_REQUEST)
        review = g.conversations.review_booking(conversation_id, customer_id=customer_id)
        return ApiResponse.json(BookingReview.model_validate(review))

    @staticmethod
    @blp.post("/<uuid:conversation_id>/booking/confirm")
    @Access.customer_required
    def confirm_booking(conversation_id: UUID, *, customer_id: UUID) -> Response:
        confirmation = ConversationResource._body(BookingConfirmation)
        receipt = g.conversations.confirm_booking(
            conversation_id, customer_id=customer_id, confirmation=confirmation,
            ticket_type_key=current_app.config["BOOKING_TICKET_TYPE_KEY"],
        )
        return ApiResponse.json(BookingReceipt.model_validate(receipt))

    @staticmethod
    @blp.post("/<uuid:conversation_id>/messages")
    @Access.guest_or_customer_required
    def submit_message(conversation_id: UUID, **owner: UUID) -> Response:
        submission = ConversationResource._body(MessageSubmission)

        joy = current_app.extensions.get("joy_service")
        if joy is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)

        # Keep the SDK out of Flask startup when Joy is disabled.
        from src.services.joy_service import JoyUnavailable

        try:
            turn = joy.submit_message(conversation_id, **owner, **submission.model_dump())
        except JoyUnavailable:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        return ApiResponse.json(ConversationTurn.model_validate(turn))

    @staticmethod
    @blp.get("/<uuid:conversation_id>/messages")
    @Access.guest_or_customer_required
    def get_history(conversation_id: UUID, **owner: UUID) -> Response:
        page = ConversationResource._page(HistoryQuery)
        history = g.conversations.get_history(conversation_id, **owner, **page)
        return ApiResponse.json(history)

    @staticmethod
    @blp.post("/<uuid:conversation_id>/close")
    @Access.guest_or_customer_required
    def close_conversation(conversation_id: UUID, **owner: UUID) -> Response:
        ConversationResource._require_empty_body()
        conversation = g.conversations.close_conversation(conversation_id, **owner)
        return ApiResponse.json(conversation)

    @staticmethod
    @blp.errorhandler(BookingUnavailable)
    @blp.errorhandler(InactiveTicketType)
    def booking_unavailable(error: Exception) -> Response:
        return ApiResponse.error(HTTPStatus.SERVICE_UNAVAILABLE)

    @staticmethod
    @blp.errorhandler(PermissionError)
    def inaccessible_conversation(error: PermissionError) -> Response:
        return ApiResponse.error(HTTPStatus.NOT_FOUND)

    @staticmethod
    @blp.errorhandler(BookingRevisionConflict)
    @blp.errorhandler(ConversationClosed)
    @blp.errorhandler(MessageConflict)
    @blp.errorhandler(PropertyRegistrationConflict)
    def conversation_conflict(error: Exception) -> Response:
        return ApiResponse.error(HTTPStatus.CONFLICT)
