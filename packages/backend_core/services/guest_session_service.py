"""Start, resume and end guest access independently of Supabase Auth."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from secrets import token_urlsafe
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.guest_session import GuestSessionRepository


@dataclass(frozen=True)
class GuestSessionAccess:
    guest_session_id: UUID
    expires_at: datetime
    token: str = field(repr=False)


class GuestSessionService:
    def __init__(self, session_factory: Callable[[], Session], *, idle_timeout_seconds: int):
        if type(idle_timeout_seconds) is not int or idle_timeout_seconds <= 0:
            raise ValueError("Guest session idle timeout must be a positive integer")
        self._session_factory = session_factory
        self._idle_timeout_seconds = idle_timeout_seconds

    def start_session(self, guest_token: str | None = None) -> GuestSessionAccess:
        """Reuse an active session. Only a server-generated token can start a new one."""
        with self._session_factory() as session, session.begin():
            guests = GuestSessionRepository(session)
            guest = guests.touch_active(guest_token, self._idle_timeout_seconds)
            if guest is None or guest_token is None:
                guest_token = token_urlsafe(32)
                guest = guests.create(guest_token, self._idle_timeout_seconds)
            return GuestSessionAccess(guest.id, guest.expires_at, guest_token)

    def require_guest(self, guest_token: str | None) -> UUID:
        return self.require_guest_access(guest_token).guest_session_id

    def require_guest_access(self, guest_token: str | None) -> GuestSessionAccess:
        """Renew the existing session and return its database expiry for the cookie."""
        if not guest_token:
            raise PermissionError("Active guest session required")
        with self._session_factory() as session, session.begin():
            guest = GuestSessionRepository(session).touch_active(guest_token, self._idle_timeout_seconds)
            if guest is None:
                raise PermissionError("Active guest session required")
            return GuestSessionAccess(guest.id, guest.expires_at, guest_token)

    def revoke_session(self, guest_token: str | None) -> None:
        with self._session_factory() as session, session.begin():
            GuestSessionRepository(session).revoke_active(guest_token)
