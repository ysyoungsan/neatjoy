"""Shared sign-in and authorisation with verified identities and PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from secrets import token_urlsafe
from threading import Barrier
from time import time
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.db.models import BusinessOwner, Conversation, GuestSession, Message
from backend_core.repositories.customer import CustomerEmailConflict, CustomerNameRequired, CustomerRepository
from backend_core.repositories.guest_session import GuestSessionRepository
from backend_core.schemas.authentication import AccountAccess, VerifiedIdentity
from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.guest_session_service import GuestSessionService


@pytest.fixture
def customer_identity():
    return VerifiedIdentity(uuid4(), f"{uuid4()}@example.test", "aal1", frozenset({"otp"}), int(time()) + 300)


def _guest_session(session, *, expired=False, revoked=False):
    token = token_urlsafe(32)
    guest_id = uuid4()
    now = datetime.now(UTC)
    session.add(GuestSession(
        id=guest_id, token_hash=sha256(token.encode()).hexdigest(),
        created_at=now - timedelta(hours=2),
        expires_at=now + timedelta(hours=-1 if expired else 1),
        revoked_at=now if revoked else None,
    ))
    session.flush()
    return token, guest_id


def test_customer_sign_in_and_protected_access(sessions, customer_identity):
    verify = Mock(return_value=customer_identity)
    service = AuthenticationService(sessions, verify)

    with pytest.raises(PermissionError):
        service.require_customer("unregistered")
    with pytest.raises(CustomerNameRequired):
        service.complete_customer_sign_in("first")

    customer_id = service.complete_customer_sign_in("first", name="Alex")
    assert customer_id != customer_identity.auth_user_id
    assert service.complete_customer_sign_in("repeat") == customer_id
    assert service.require_customer("current") == customer_id
    assert service.require_customer_access("stream") == AccountAccess(customer_id, customer_identity.expires_at)

    verify.return_value = replace(customer_identity, auth_user_id=uuid4())
    with pytest.raises(PermissionError):
        service.require_customer("another")
    with pytest.raises(CustomerEmailConflict):
        service.complete_customer_sign_in("another", name="Sam")
    assert [call.args[0] for call in verify.call_args_list] == [
        "unregistered", "first", "first", "repeat", "current", "stream", "another", "another",
    ]


@pytest.mark.parametrize("returning", [False, True])
def test_sign_in_transfers_all_conversations_from_only_one_guest_session(sessions, customer_identity, returning):
    service = AuthenticationService(sessions, Mock(return_value=customer_identity))
    existing = service.complete_customer_sign_in("first", name="Alex") if returning else None
    guests = GuestSessionService(sessions, idle_timeout_seconds=3600)
    guest = guests.start_session()
    token, guest_id = guest.token, guest.guest_session_id
    open_id, closed_id, other_id, message_id = uuid4(), uuid4(), uuid4(), uuid4()
    draft = {"bathroom_count": 2}
    with sessions() as session, session.begin():
        _, other_guest_id = _guest_session(session)
        session.add_all([
            Conversation(id=open_id, guest_session_id=guest_id, booking_draft=draft, booking_revision=1),
            Conversation(id=closed_id, guest_session_id=guest_id, status="closed"),
            Conversation(id=other_id, guest_session_id=other_guest_id),
        ])
        session.flush()
        session.add(Message(
            id=message_id, conversation_id=closed_id, sequence_no=1,
            role="customer", content_json={"text": "Can I get a quote?"},
        ))

    customer_id = service.complete_customer_sign_in(
        "current", name=None if returning else "Alex", guest_token=token,
    )
    if returning:
        assert customer_id == existing
    assert service.require_customer("current") == customer_id
    assert service.complete_customer_sign_in("retry", guest_token=token) == customer_id
    with pytest.raises(PermissionError):
        guests.require_guest(token)
    with sessions() as session:
        for conversation_id, status in [(open_id, "open"), (closed_id, "closed")]:
            conversation = session.get(Conversation, conversation_id)
            assert conversation.customer_id == customer_id
            assert conversation.guest_session_id is None
            assert conversation.status == status
            assert conversation.selected_customer_property_id is None
            if status == "open":
                assert conversation.booking_draft == draft
                assert conversation.booking_revision == 1
        assert session.get(GuestSession, guest_id).revoked_at is not None
        assert session.get(GuestSession, other_guest_id).revoked_at is None
        assert session.get(Conversation, other_id).guest_session_id == other_guest_id
        message = session.get(Message, message_id)
        assert message.conversation_id == closed_id
        assert message.content_json == {"text": "Can I get a quote?"}


@pytest.mark.parametrize("case", ["unknown", "expired", "revoked", "digest", "absent"])
def test_invalid_guest_token_grants_no_history(sessions, customer_identity, case):
    service = AuthenticationService(sessions, Mock(return_value=customer_identity))
    conversation_id = uuid4()
    with sessions() as session, session.begin():
        token, guest_id = _guest_session(session, expired=case == "expired", revoked=case == "revoked")
        session.add(Conversation(id=conversation_id, guest_session_id=guest_id))
    if case == "unknown":
        token = token_urlsafe(32)
    elif case == "digest":
        token = sha256(token.encode()).hexdigest()
    elif case == "absent":
        token = None

    customer_id = service.complete_customer_sign_in("current", name="Alex", guest_token=token)
    assert service.require_customer("current") == customer_id
    with sessions() as session:
        assert session.get(Conversation, conversation_id).guest_session_id == guest_id
        assert (session.get(GuestSession, guest_id).revoked_at is not None) == (case == "revoked")


def test_sign_in_revokes_a_guest_session_without_conversations(sessions, customer_identity):
    with sessions() as session, session.begin():
        token, guest_id = _guest_session(session)
    service = AuthenticationService(sessions, Mock(return_value=customer_identity))
    service.complete_customer_sign_in("current", name="Alex", guest_token=token)
    with sessions() as session:
        assert session.get(GuestSession, guest_id).revoked_at is not None


def test_sign_in_rolls_back_customer_transfer_and_revocation_together(sessions, customer_identity, monkeypatch):
    conversation_id = uuid4()
    with sessions() as session, session.begin():
        token, guest_id = _guest_session(session)
        session.add(Conversation(id=conversation_id, guest_session_id=guest_id))

    transfer = GuestSessionRepository.transfer_conversations

    def fail_after_transfer(repository, **kwargs):
        transfer(repository, **kwargs)
        raise RuntimeError("Interrupted sign-in")

    monkeypatch.setattr(GuestSessionRepository, "transfer_conversations", fail_after_transfer)
    service = AuthenticationService(sessions, Mock(return_value=customer_identity))
    with pytest.raises(RuntimeError, match="Interrupted sign-in"):
        service.complete_customer_sign_in("current", name="Alex", guest_token=token)
    with sessions() as session:
        assert CustomerRepository(session).get_by_auth_user_id(customer_identity.auth_user_id) is None
        assert session.get(GuestSession, guest_id).revoked_at is None
        assert session.get(Conversation, conversation_id).guest_session_id == guest_id


def test_concurrent_sign_ins_cannot_split_or_reclaim_guest_history(fresh_postgres_engine, customer_identity):
    sessions = partial(Session, fresh_postgres_engine)
    open_id, closed_id = uuid4(), uuid4()
    with sessions() as session, session.begin():
        token, guest_id = _guest_session(session)
        session.add(Conversation(id=open_id, guest_session_id=guest_id))
        session.add(Conversation(id=closed_id, guest_session_id=guest_id, status="closed"))
    identities = {
        "first": customer_identity,
        "second": replace(customer_identity, auth_user_id=uuid4(), email="another@example.test"),
    }
    service = AuthenticationService(sessions, identities.__getitem__)
    ready = Barrier(2, timeout=10)

    def sign_in(access_token):
        ready.wait()
        return service.complete_customer_sign_in(access_token, name="Alex", guest_token=token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(sign_in, identities)
    assert first != second
    with sessions() as session:
        owner = session.get(Conversation, open_id).customer_id
        assert owner in (first, second)
        assert session.get(Conversation, closed_id).customer_id == owner
        assert session.get(GuestSession, guest_id).revoked_at is not None
    other_token = "second" if owner == first else "first"
    assert service.complete_customer_sign_in(other_token, guest_token=token) != owner
    with sessions() as session:
        assert session.get(Conversation, open_id).customer_id == owner
        assert session.get(Conversation, closed_id).customer_id == owner


def test_owner_access_requires_an_active_owner_on_every_request(fresh_postgres_engine, owner_admin):
    identity = VerifiedIdentity(uuid4(), "owner@example.test", "aal2", frozenset({"password", "totp"}), int(time()) + 300)
    sessions = partial(Session, fresh_postgres_engine)
    service = AuthenticationService(sessions, Mock(return_value=identity))

    with pytest.raises(PermissionError):
        service.require_business_owner("unknown")

    owner_id = uuid4()
    with owner_admin.begin():
        owner = BusinessOwner(id=owner_id, auth_user_id=identity.auth_user_id, is_active=True)
        owner_admin.add(owner)
    assert service.require_business_owner("current") == owner_id
    assert service.require_business_owner_access("current") == AccountAccess(owner_id, identity.expires_at)

    with owner_admin.begin():
        owner.is_active = False
    with pytest.raises(PermissionError):
        service.require_business_owner("current")
    with sessions() as session:
        assert CustomerRepository(session).get_by_auth_user_id(identity.auth_user_id) is None


@pytest.mark.parametrize("level, methods", [
    ("aal1", {"password"}), ("aal1", {"password", "totp"}),
    ("aal2", {"password"}), ("aal2", {"otp", "totp"}), ("aal2", {"totp"}),
])
def test_owner_rejects_incomplete_mfa_before_database_access(level, methods):
    identity = VerifiedIdentity(uuid4(), "owner@example.test", level, frozenset(methods), int(time()) + 300)
    sessions = Mock()
    service = AuthenticationService(sessions, Mock(return_value=identity))
    with pytest.raises(PermissionError):
        service.require_business_owner("token")
    sessions.assert_not_called()


def test_owner_credentials_cannot_create_or_access_a_customer():
    identity = VerifiedIdentity(uuid4(), "owner@example.test", "aal2", frozenset({"password", "totp"}), int(time()) + 300)
    sessions = Mock()
    service = AuthenticationService(sessions, Mock(return_value=identity))
    with pytest.raises(PermissionError):
        service.complete_customer_sign_in("token", name="Alex")
    with pytest.raises(PermissionError):
        service.require_customer("token")
    sessions.assert_not_called()
