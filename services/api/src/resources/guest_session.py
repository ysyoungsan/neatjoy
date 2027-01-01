from http import HTTPStatus

from backend_core.services.guest_session_service import GuestSessionService
from flask import Blueprint, Response, abort, current_app, request

from src.access import GuestSessionCookie

blp = Blueprint("guest_session", __name__)


class GuestSessionResource:
    @staticmethod
    @blp.route("/guest-session", methods=["POST", "DELETE"])
    def manage() -> Response:
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            abort(HTTPStatus.FORBIDDEN)

        service: GuestSessionService | None = current_app.extensions.get("guest_session_service")
        if service is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)

        cookie = GuestSessionCookie()
        response = Response(status=HTTPStatus.NO_CONTENT)
        if request.method == "DELETE":
            service.revoke_session(cookie.token)
            cookie.clear(response)
        else:
            cookie.set(response, service.start_session(cookie.token))
        return response
