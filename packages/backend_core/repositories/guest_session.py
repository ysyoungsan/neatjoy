"""Guest access and conversation ownership in the caller's transaction."""

import re
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, func, insert, literal, select, update
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, GuestSession


class GuestSessionRepository:
    # A URL-safe token made from 32 random bytes, without Base64 padding.
    _TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")

    def __init__(self, session: Session):
        self._session = session

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    @staticmethod
    def hash_token(token: str) -> str:
        return sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _activity(idle_timeout_seconds: int) -> dict:
        # Count elapsed seconds, even when a local calendar day spans 23 or 25 hours.
        now = func.statement_timestamp()
        timeout = literal(idle_timeout_seconds) * timedelta(seconds=1)
        return {"last_seen_at": now, "expires_at": now + timeout}

    def create(self, token: str, idle_timeout_seconds: int) -> GuestSession:
        self._require_transaction()
        return self._session.scalars(
            insert(GuestSession)
            .values(token_hash=self.hash_token(token), **self._activity(idle_timeout_seconds))
            .returning(GuestSession)
        ).one()

    @staticmethod
    def _active():
        return and_(GuestSession.revoked_at.is_(None), GuestSession.expires_at > func.clock_timestamp())

    @classmethod
    def active_id_query(cls, guest_session_id: UUID, *, for_update: bool = False):
        """Lock the session before guest writes to serialise them with sign-in."""
        query = select(GuestSession.id).where(GuestSession.id == guest_session_id, cls._active())
        return query.with_for_update() if for_update else query

    def _active_update(self, token: str | None):
        self._require_transaction()
        if not isinstance(token, str) or not self._TOKEN.fullmatch(token):
            return None
        return update(GuestSession).where(GuestSession.token_hash == self.hash_token(token), self._active())

    def touch_active(self, token: str | None, idle_timeout_seconds: int) -> GuestSession | None:
        """Check access and renew the inactivity deadline in one database statement."""
        statement = self._active_update(token)
        if statement is None:
            return None
        return self._session.scalar(
            statement.values(**self._activity(idle_timeout_seconds)).returning(GuestSession)
        )

    def revoke_active(self, token: str | None) -> UUID | None:
        statement = self._active_update(token)
        if statement is None:
            return None
        return self._session.scalar(
            statement.values(revoked_at=func.clock_timestamp()).returning(GuestSession.id)
        )

    def transfer_conversations(self, *, guest_token: str, customer_id: UUID) -> None:
        """Only the sign-in that revokes the session can claim its entire history."""
        guest_id = self.revoke_active(guest_token)
        if guest_id is None:
            return

        self._session.execute(
            update(Conversation)
            .where(Conversation.guest_session_id == guest_id)
            .values(guest_session_id=None, customer_id=customer_id)
        )
