from http import HTTPStatus
from uuid import UUID

from backend_core.services.conversation_service import ConversationService
from flask import Blueprint, Response, abort, current_app, g, request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from src.access import Access
from src.schemas import ConversationQuery, HistoryQuery, MessageSubmission, PageQuery

blp = Blueprint("conversations", __name__, url_prefix="/conversations")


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
    @blp.after_request
    def prepare_response(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _require_empty_body() -> None:
        if request.get_data() and request.get_json() != {}:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    def _page(query: type[PageQuery]) -> dict[str, int]:
        for _, values in request.args.lists():
            if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
                abort(HTTPStatus.BAD_REQUEST)
        return query.model_validate(request.args).model_dump()

    @staticmethod
    @blp.post("")
    @Access.guest_or_customer_required
    def create_conversation(**owner: UUID) -> tuple[dict, int]:
        ConversationResource._require_empty_body()
        conversation = g.conversations.create_conversation(**owner)
        return conversation.model_dump(mode="json"), HTTPStatus.CREATED

    @staticmethod
    @blp.get("")
    @Access.guest_or_customer_required
    def list_conversations(**owner: UUID) -> dict:
        page = ConversationResource._page(ConversationQuery)
        conversations = g.conversations.list_conversations(**owner, **page)
        return {"conversations": [item.model_dump(mode="json") for item in conversations]}

    @staticmethod
    @blp.post("/<uuid:conversation_id>/messages")
    @Access.guest_or_customer_required
    def submit_message(conversation_id: UUID, **owner: UUID) -> dict:
        if not request.is_json:
            abort(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        submission = MessageSubmission.model_validate_json(request.get_data())
        try:
            message = g.conversations.submit_message(conversation_id, **owner, **submission.model_dump())
        except ValueError:
            # The conversation is closed, the key conflicts or the reply target is unavailable.
            abort(HTTPStatus.CONFLICT)
        return message.model_dump(mode="json")

    @staticmethod
    @blp.get("/<uuid:conversation_id>/messages")
    @Access.guest_or_customer_required
    def get_history(conversation_id: UUID, **owner: UUID) -> dict:
        page = ConversationResource._page(HistoryQuery)
        history = g.conversations.get_history(conversation_id, **owner, **page)
        return history.model_dump(mode="json")

    @staticmethod
    @blp.post("/<uuid:conversation_id>/close")
    @Access.guest_or_customer_required
    def close_conversation(conversation_id: UUID, **owner: UUID) -> dict:
        ConversationResource._require_empty_body()
        conversation = g.conversations.close_conversation(conversation_id, **owner)
        return conversation.model_dump(mode="json")

    @staticmethod
    @blp.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> tuple[dict, int]:
        return {"error": error.name}, error.code

    @staticmethod
    @blp.errorhandler(ValidationError)
    def invalid_input(error: ValidationError) -> tuple[dict, int]:
        return {"error": "Bad Request"}, HTTPStatus.BAD_REQUEST

    @staticmethod
    @blp.errorhandler(PermissionError)
    def inaccessible_conversation(error: PermissionError) -> tuple[dict, int]:
        return {"error": "Not Found"}, HTTPStatus.NOT_FOUND

    @staticmethod
    @blp.errorhandler(SQLAlchemyError)
    def unavailable(error: Exception) -> tuple[dict, int]:
        current_app.logger.warning("Conversation service dependency unavailable.")
        return {"error": "Service Unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE
