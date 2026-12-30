"""Guest access, activity and revocation against PostgreSQL."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import func, literal, select, text

from backend_core.db.models import Conversation, GuestSession
from backend_core.repositories.guest_session import GuestSessionRepository
from backend_core.services.guest_session_service import GuestSessionService


@pytest.fixture
def guests(sessions):
    return GuestSessionService(sessions, idle_timeout_seconds=86400)


def test_creation_uses_a_fresh_secret_and_stores_only_its_digest(guests, sessions):
    unknown = token_urlsafe(32)
    first = guests.start_session(unknown)
    second = guests.start_session()
    assert len({first.token, second.token, unknown}) == 3
    assert first.guest_session_id != second.guest_session_id
    assert first.token not in repr(first)
    with sessions() as session:
        guest = session.get(GuestSession, first.guest_session_id)
        assert guest.token_hash == sha256(first.token.encode()).hexdigest()
        assert guest.revoked_at is None
        assert first.expires_at == guest.expires_at == guest.last_seen_at + timedelta(days=1)


@pytest.mark.parametrize("resume", [True, False])
def test_valid_activity_renews_the_same_session_from_database_time(guests, sessions, resume):
    access = guests.start_session()
    with sessions() as session, session.begin():
        guest = session.get(GuestSession, access.guest_session_id)
        guest.created_at -= timedelta(hours=23)
        guest.last_seen_at -= timedelta(hours=23)
        guest.expires_at -= timedelta(hours=23)
        before = session.scalar(select(func.clock_timestamp()))

    renewed = guests.start_session(access.token) if resume else guests.require_guest_access(access.token)
    assert renewed.token == access.token
    assert renewed.guest_session_id == access.guest_session_id

    with sessions() as session:
        guest = session.get(GuestSession, access.guest_session_id)
        assert before <= guest.last_seen_at <= session.scalar(select(func.clock_timestamp()))
        assert renewed.expires_at == guest.expires_at == guest.last_seen_at + timedelta(days=1)
    assert guests.require_guest(access.token) == access.guest_session_id


@pytest.mark.parametrize("stamp", ["2026-04-04T12:00:00+11:00", "2026-10-03T12:00:00+10:00"])
def test_idle_timeout_spans_exactly_24_hours_across_sydney_clock_changes(db_session, stamp):
    start = datetime.fromisoformat(stamp)
    with db_session.begin(), patch("backend_core.repositories.guest_session.func") as clock:
        db_session.execute(text("SET LOCAL TIME ZONE 'Australia/Sydney'"))
        clock.statement_timestamp.return_value = literal(start)
        activity = GuestSessionRepository._activity(86400)
        expiry = db_session.scalar(select(activity["expires_at"]))
    assert expiry.utcoffset() != start.utcoffset()
    assert expiry.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=24)


@pytest.mark.parametrize("reason", ["expired", "revoked"])
def test_expired_or_revoked_token_cannot_resume_or_recover_old_history(guests, sessions, reason):
    original = guests.start_session()
    conversation_id = uuid4()
    with sessions() as session, session.begin():
        guest = session.get(GuestSession, original.guest_session_id)
        session.add(Conversation(id=conversation_id, guest_session_id=guest.id))
        if reason == "expired":
            guest.created_at -= timedelta(days=2)
            guest.last_seen_at -= timedelta(days=2)
            guest.expires_at = func.clock_timestamp()
        last_seen = guest.last_seen_at
    if reason == "revoked":
        guests.revoke_session(original.token)
        guests.revoke_session(original.token)

    with pytest.raises(PermissionError):
        guests.require_guest(original.token)
    replacement = guests.start_session(original.token)
    assert replacement.token != original.token
    assert replacement.guest_session_id != original.guest_session_id
    with sessions() as session:
        old = session.get(GuestSession, original.guest_session_id)
        assert old.last_seen_at == last_seen
        assert (old.revoked_at is not None) == (reason == "revoked")
        assert session.get(Conversation, conversation_id).guest_session_id == old.id


def test_access_check_never_creates_a_session_or_accepts_a_stored_digest(guests, sessions):
    access = guests.start_session()
    digest = sha256(access.token.encode()).hexdigest()
    count = select(func.count()).select_from(GuestSession)
    with sessions() as session:
        before = session.scalar(count)
    for token in (None, "", "malformed", digest, token_urlsafe(32)):
        with pytest.raises(PermissionError):
            guests.require_guest(token)
        guests.revoke_session(token)
    with sessions() as session:
        guest = session.get(GuestSession, access.guest_session_id)
        assert guest.revoked_at is None
        assert guest.expires_at == access.expires_at
        assert session.scalar(count) == before
