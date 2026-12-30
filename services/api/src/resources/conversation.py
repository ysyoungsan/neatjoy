from http import HTTPStatus
from uuid import UUID

from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.conversation_service import ConversationService
from backend_core.services.guest_session_service import GuestSessionAccess, GuestSessionService
from flask import Blueprint, Response, abort, current_app, g, request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable
from src.resources.guest_session import GuestSessionCookie
from src.schemas import ConversationQuery, HistoryQuery, MessageSubmission, PageQuery

blp = Blueprint("conversations", __name__, url_prefix="/conversations")


class ConversationResource:
    """Scope every conversation operation to one verified customer or guest."""

    @staticmethod
    @blp.before_request
    def prepare_request() -> None:
        if request.method == "OPTIONS":
            return
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(HTTPStatus.FORBIDDEN)

        request.max_content_length = current_app.config["CONVERSATION_MAX_REQUEST_BYTES"]
        if request.method == "POST" and request.args:
            abort(HTTPStatus.BAD_REQUEST)

        service: ConversationService | None = current_app.extensions.get("conversation_service")
        if service is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        g.conversations = service

        # An explicit credential must never fall back to a guest cookie.
        if "Authorization" in request.headers:
            g.owner = {"customer_id": ConversationResource._require_customer()}
        else:
            g.guest = ConversationResource._require_guest()
            g.owner = {"guest_session_id": g.guest.guest_session_id}

    @staticmethod
    def _require_customer() -> UUID:
        parts = request.headers["Authorization"].split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            abort(HTTPStatus.UNAUTHORIZED)
        auth: AuthenticationService | None = current_app.extensions.get("authentication_service")
        if auth is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        try:
            return auth.require_customer(parts[1])
        except InvalidAccessToken:
            abort(HTTPStatus.UNAUTHORIZED)
        except PermissionError:
            abort(HTTPStatus.FORBIDDEN)

    @staticmethod
    def _require_guest() -> GuestSessionAccess:
        guests: GuestSessionService | None = current_app.extensions.get("guest_session_service")
        if guests is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        try:
            return guests.require_guest_access(GuestSessionCookie().token)
        except PermissionError:
            abort(HTTPStatus.UNAUTHORIZED)

    @staticmethod
    @blp.after_request
    def prepare_response(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        guest = g.pop("guest", None)
        if guest is not None and response.status_code < 300:
            GuestSessionCookie().set(response, guest)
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
    def create_conversation() -> tuple[dict, int]:
        ConversationResource._require_empty_body()
        conversation = g.conversations.create_conversation(**g.owner)
        return conversation.model_dump(mode="json"), HTTPStatus.CREATED

    @staticmethod
    @blp.get("")
    def list_conversations() -> dict:
        page = ConversationResource._page(ConversationQuery)
        conversations = g.conversations.list_conversations(**g.owner, **page)
        return {"conversations": [item.model_dump(mode="json") for item in conversations]}

    @staticmethod
    @blp.post("/<uuid:conversation_id>/messages")
    def submit_message(conversation_id: UUID) -> dict:
        if not request.is_json:
            abort(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        submission = MessageSubmission.model_validate_json(request.get_data())
        try:
            message = g.conversations.submit_message(conversation_id, **g.owner, **submission.model_dump())
        except ValueError:
            # The conversation is closed, the key conflicts or the reply target is unavailable.
            abort(HTTPStatus.CONFLICT)
        return message.model_dump(mode="json")

    @staticmethod
    @blp.get("/<uuid:conversation_id>/messages")
    def get_history(conversation_id: UUID) -> dict:
        page = ConversationResource._page(HistoryQuery)
        history = g.conversations.get_history(conversation_id, **g.owner, **page)
        return history.model_dump(mode="json")

    @staticmethod
    @blp.post("/<uuid:conversation_id>/close")
    def close_conversation(conversation_id: UUID) -> dict:
        ConversationResource._require_empty_body()
        conversation = g.conversations.close_conversation(conversation_id, **g.owner)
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
    @blp.errorhandler(SupabaseAuthUnavailable)
    def unavailable(error: Exception) -> tuple[dict, int]:
        current_app.logger.warning("Conversation service dependency unavailable.")
        return {"error": "Service Unavailable"}, HTTPStatus.SERVICE_UNAVAILABLE
