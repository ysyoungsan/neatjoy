"""Guest access and conversation ownership in the caller's transaction."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, GuestSession


class GuestSessionRepository:
    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def hash_token(token: str) -> str:
        return sha256(token.encode("utf-8")).hexdigest()

    def transfer_conversations(self, *, guest_token: str, customer_id: UUID) -> None:
        """Transfer the entire guest history without changing statuses or messages."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if not isinstance(guest_token, str) or not guest_token.strip():
            return

        guest_id = self._revoke_active(guest_token)
        if guest_id is None:
            return

        self._session.execute(
            update(Conversation)
            .where(Conversation.guest_session_id == guest_id)
            .values(guest_session_id=None, customer_id=customer_id)
        )

    def _revoke_active(self, token: str) -> UUID | None:
        """Only one sign-in can revoke this session and claim its conversations."""
        return self._session.scalar(
            update(GuestSession)
            .where(
                GuestSession.token_hash == self.hash_token(token),
                GuestSession.revoked_at.is_(None),
                GuestSession.expires_at > func.clock_timestamp(),
            )
            .values(revoked_at=func.clock_timestamp())
            .returning(GuestSession.id)
        )
