from http import HTTPStatus

from backend_core.services.guest_session_service import GuestSessionService
from flask import Blueprint, Response, current_app, request
from sqlalchemy.exc import SQLAlchemyError

from src.access import GuestSessionCookie

blp = Blueprint("guest_session", __name__)


class GuestSessionResource:
    @staticmethod
    @blp.route("/guest-session", methods=["POST", "DELETE"])
    def manage() -> Response:
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return Response(status=HTTPStatus.FORBIDDEN)

        service: GuestSessionService | None = current_app.extensions.get("guest_session_service")
        if service is None:
            return Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        cookie = GuestSessionCookie()
        response = Response(status=HTTPStatus.NO_CONTENT)
        response.headers["Cache-Control"] = "no-store"
        try:
            if request.method == "DELETE":
                service.revoke_session(cookie.token)
                cookie.clear(response)
            else:
                cookie.set(response, service.start_session(cookie.token))
        except SQLAlchemyError:
            current_app.logger.warning("Guest session database operation failed.")
            return Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return response
