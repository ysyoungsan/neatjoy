from http import HTTPStatus

from backend_core.services.guest_session_service import GuestSessionAccess, GuestSessionService
from flask import Blueprint, Response, current_app, request
from sqlalchemy.exc import SQLAlchemyError

blp = Blueprint("guest_session", __name__)


class GuestSessionCookie:
    """Keep the guest credential in a host-only cookie, out of response bodies."""

    def __init__(self):
        self.secure = current_app.config["GUEST_SESSION_COOKIE_SECURE"]
        self.name = "__Host-neatjoy_guest" if self.secure else "neatjoy_guest"

    @property
    def token(self) -> str | None:
        return request.cookies.get(self.name)

    def set(self, response: Response, guest: GuestSessionAccess) -> None:
        response.set_cookie(
            self.name, guest.token, expires=guest.expires_at, secure=self.secure, httponly=True, samesite="Lax",
        )

    def clear(self, response: Response) -> None:
        response.delete_cookie(self.name, secure=self.secure, httponly=True, samesite="Lax")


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
