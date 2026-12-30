from http import HTTPStatus

from backend_core.services.guest_session_service import GuestSessionService
from flask import Blueprint, Response, current_app, request
from sqlalchemy.exc import SQLAlchemyError

blp = Blueprint("guest_session", __name__)


class GuestSessionResource:
    """Keep the guest credential in a host-only cookie, out of response bodies."""

    @staticmethod
    @blp.route("/guest-session", methods=["POST", "DELETE"])
    def manage() -> Response:
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return Response(status=HTTPStatus.FORBIDDEN)

        service: GuestSessionService | None = current_app.extensions.get("guest_session_service")
        if service is None:
            return Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

        secure = current_app.config["GUEST_SESSION_COOKIE_SECURE"]
        name = "__Host-neatjoy_guest" if secure else "neatjoy_guest"
        token = request.cookies.get(name)
        response = Response(status=HTTPStatus.NO_CONTENT)
        response.headers["Cache-Control"] = "no-store"
        try:
            if request.method == "DELETE":
                service.revoke_session(token)
                response.delete_cookie(name, secure=secure, httponly=True, samesite="Lax")
            else:
                guest = service.start_session(token)
                response.set_cookie(
                    name, guest.token, expires=guest.expires_at, secure=secure, httponly=True, samesite="Lax",
                )
        except SQLAlchemyError:
            current_app.logger.warning("Guest session database operation failed.")
            return Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        return response
