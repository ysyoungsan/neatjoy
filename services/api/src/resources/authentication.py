from http import HTTPStatus

from backend_core.repositories.customer import CustomerEmailConflict, CustomerNameRequired
from backend_core.services.authentication_service import AuthenticationService
from flask import Blueprint, Response, abort, current_app, jsonify, request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable
from src.resources.guest_session import GuestSessionCookie
from src.schemas import CustomerSignInRequest, CustomerSignInResult

blp = Blueprint("authentication", __name__)


class AuthenticationResource:
    @staticmethod
    def bearer_token() -> str:
        parts = request.headers.get("Authorization", "").split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            abort(HTTPStatus.UNAUTHORIZED)
        return parts[1]

    @staticmethod
    def service() -> AuthenticationService:
        auth = current_app.extensions.get("authentication_service")
        if auth is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        return auth

    @staticmethod
    def _sign_in_request() -> CustomerSignInRequest:
        request.max_content_length = current_app.config["SIGN_IN_MAX_REQUEST_BYTES"]
        body = request.get_data()
        if not body:
            return CustomerSignInRequest()
        if not request.is_json:
            abort(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            return CustomerSignInRequest.model_validate_json(body)
        except ValidationError:
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    @blp.post("/auth/customer/sign-in/complete")
    def complete_customer_sign_in() -> Response | tuple[dict, int]:
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(HTTPStatus.FORBIDDEN)
        if request.args:
            abort(HTTPStatus.BAD_REQUEST)

        token = AuthenticationResource.bearer_token()
        auth = AuthenticationResource.service()
        details = AuthenticationResource._sign_in_request()
        cookie = GuestSessionCookie()
        guest_token = cookie.token
        try:
            customer_id = auth.complete_customer_sign_in(token, name=details.name, guest_token=guest_token)
        except InvalidAccessToken:
            abort(HTTPStatus.UNAUTHORIZED)
        except PermissionError:
            abort(HTTPStatus.FORBIDDEN)
        except CustomerNameRequired:
            return {"error": "Name required"}, HTTPStatus.BAD_REQUEST
        except CustomerEmailConflict:
            abort(HTTPStatus.CONFLICT)
        except (SupabaseAuthUnavailable, SQLAlchemyError):
            current_app.logger.warning("Customer sign-in dependency unavailable.")
            abort(HTTPStatus.SERVICE_UNAVAILABLE)

        result = CustomerSignInResult(customer_id=customer_id)
        response = jsonify(result.model_dump(mode="json"))
        # The service commits the transfer and revocation before returning.
        if guest_token is not None:
            cookie.clear(response)
        return response

    @staticmethod
    @blp.after_request
    def prevent_caching(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    @blp.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> tuple[dict, int]:
        return {"error": error.name}, error.code
