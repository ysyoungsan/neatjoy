"""Flask access checks. Business operations still enforce access to individual records."""

from contextlib import contextmanager
from functools import wraps
from http import HTTPStatus
from uuid import UUID

from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.guest_session_service import GuestSessionAccess, GuestSessionService
from flask import Response, abort, after_this_request, current_app, request

from src.clients.supabase_auth_client import InvalidAccessToken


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


class Access:
    """Pass verified NeatJoy access to each protected view as keyword arguments."""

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
    @contextmanager
    def authentication_errors():
        """Translate only errors from verifying credentials, never business permissions."""
        try:
            yield
        except InvalidAccessToken:
            abort(HTTPStatus.UNAUTHORIZED)
        except PermissionError:
            abort(HTTPStatus.FORBIDDEN)

    @staticmethod
    def _customer() -> dict[str, UUID]:
        token = Access.bearer_token()
        return {"customer_id": Access.service().require_customer(token)}

    @staticmethod
    def _business_owner() -> dict[str, UUID]:
        token = Access.bearer_token()
        return {"business_owner_id": Access.service().require_business_owner(token)}

    @staticmethod
    def _guest_or_customer() -> dict[str, UUID]:
        # An explicit credential must never fall back to a guest cookie.
        if "Authorization" in request.headers:
            return Access._customer()

        guests: GuestSessionService | None = current_app.extensions.get("guest_session_service")
        if guests is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        cookie = GuestSessionCookie()
        try:
            guest = guests.require_guest_access(cookie.token)
        except PermissionError:
            abort(HTTPStatus.UNAUTHORIZED)

        @after_this_request
        def renew_cookie(response: Response) -> Response:
            if 200 <= response.status_code < 300:
                cookie.set(response, guest)
            return response

        return {"guest_session_id": guest.guest_session_id}

    @staticmethod
    def _protect(view, resolve):
        @wraps(view)
        def protected(*args, **kwargs):
            if request.headers.get("Sec-Fetch-Site") == "cross-site":
                abort(HTTPStatus.FORBIDDEN)
            with Access.authentication_errors():
                identity = resolve()
            return view(*args, **kwargs, **identity)

        return protected

    @staticmethod
    def customer_required(view):
        return Access._protect(view, Access._customer)

    @staticmethod
    def business_owner_required(view):
        return Access._protect(view, Access._business_owner)

    @staticmethod
    def customer_stream_required(view):
        def resolve():
            token = Access.bearer_token()
            return {"access": Access.service().require_customer_access(token)}

        return Access._protect(view, resolve)

    @staticmethod
    def business_owner_stream_required(view):
        def resolve():
            token = Access.bearer_token()
            return {"access": Access.service().require_business_owner_access(token)}

        return Access._protect(view, resolve)

    @staticmethod
    def guest_or_customer_required(view):
        return Access._protect(view, Access._guest_or_customer)
