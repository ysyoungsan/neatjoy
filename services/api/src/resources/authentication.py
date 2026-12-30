from http import HTTPStatus

from backend_core.repositories.customer import CustomerEmailConflict, CustomerNameRequired
from flask import Blueprint, Response, abort, current_app, jsonify, request
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException

from src.access import Access, GuestSessionCookie
from src.schemas import CustomerSignInRequest, CustomerSignInResult

blp = Blueprint("authentication", __name__)
blp.after_request(Access.prevent_caching)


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
    def complete_customer_sign_in() -> Response | tuple[dict, int]:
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
            return {"error": "Name required"}, HTTPStatus.BAD_REQUEST
        except CustomerEmailConflict:
            abort(HTTPStatus.CONFLICT)

        result = CustomerSignInResult(customer_id=customer_id)
        response = jsonify(result.model_dump(mode="json"))
        # The service commits the transfer and revocation before returning.
        if guest_token is not None:
            cookie.clear(response)
        return response

    @staticmethod
    @blp.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> tuple[dict, int]:
        return {"error": error.name}, error.code
