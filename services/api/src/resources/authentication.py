from http import HTTPStatus

from backend_core.repositories.customer import CustomerEmailConflict, CustomerNameRequired
from flask import Blueprint, Response, abort, current_app, request
from pydantic import ValidationError

from src.access import Access, GuestSessionCookie
from src.responses import ApiResponse
from src.schemas import CustomerSignInRequest, CustomerSignInResult, ErrorResponse

blp = Blueprint("authentication", __name__)


class AuthenticationResource:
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
    def complete_customer_sign_in() -> Response:
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(HTTPStatus.FORBIDDEN)
        if request.args:
            abort(HTTPStatus.BAD_REQUEST)

        token = Access.bearer_token()
        auth = Access.service()
        details = AuthenticationResource._sign_in_request()
        cookie = GuestSessionCookie()
        guest_token = cookie.token
        try:
            with Access.authentication_errors():
                customer_id = auth.complete_customer_sign_in(token, name=details.name, guest_token=guest_token)
        except CustomerNameRequired:
            return ApiResponse.json(ErrorResponse(code="name_required", error="Name required"), HTTPStatus.BAD_REQUEST)
        except CustomerEmailConflict:
            abort(HTTPStatus.CONFLICT)

        response = ApiResponse.json(CustomerSignInResult(customer_id=customer_id))
        # The service commits the transfer and revocation before returning.
        if guest_token is not None:
            cookie.clear(response)
        return response
