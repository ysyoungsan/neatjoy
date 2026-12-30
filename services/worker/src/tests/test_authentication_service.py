"""Shared sign-in and authorisation with verified identities and PostgreSQL."""

from dataclasses import replace
from functools import partial
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.db.models import BusinessOwner
from backend_core.repositories.customer import CustomerEmailConflict, CustomerRepository
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.services.authentication_service import AuthenticationService


@pytest.fixture
def customer_identity():
    return VerifiedIdentity(uuid4(), f"{uuid4()}@example.test", "aal1", frozenset({"otp"}))


def test_customer_sign_in_and_protected_access(db_session, customer_identity):
    verify = Mock(return_value=customer_identity)
    sessions = partial(Session, db_session.get_bind(), join_transaction_mode="create_savepoint")
    service = AuthenticationService(sessions, verify)

    with pytest.raises(PermissionError):
        service.require_customer("unregistered")
    with pytest.raises(ValueError, match="name is required"):
        service.complete_customer_sign_in("first")

    customer_id = service.complete_customer_sign_in("first", name="Alex")
    assert customer_id != customer_identity.auth_user_id
    assert service.complete_customer_sign_in("repeat") == customer_id
    assert service.require_customer("current") == customer_id

    verify.return_value = replace(customer_identity, auth_user_id=uuid4())
    with pytest.raises(PermissionError):
        service.require_customer("another")
    with pytest.raises(CustomerEmailConflict):
        service.complete_customer_sign_in("another", name="Sam")
    assert [call.args[0] for call in verify.call_args_list] == [
        "unregistered", "first", "first", "repeat", "current", "another", "another",
    ]


def test_owner_access_requires_an_active_owner_on_every_request(fresh_postgres_engine, owner_admin):
    identity = VerifiedIdentity(uuid4(), "owner@example.test", "aal2", frozenset({"password", "totp"}))
    sessions = partial(Session, fresh_postgres_engine)
    service = AuthenticationService(sessions, Mock(return_value=identity))

    with pytest.raises(PermissionError):
        service.require_business_owner("unknown")

    owner_id = uuid4()
    with owner_admin.begin():
        owner = BusinessOwner(id=owner_id, auth_user_id=identity.auth_user_id, is_active=True)
        owner_admin.add(owner)
    assert service.require_business_owner("current") == owner_id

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
    identity = VerifiedIdentity(uuid4(), "owner@example.test", level, frozenset(methods))
    sessions = Mock()
    service = AuthenticationService(sessions, Mock(return_value=identity))
    with pytest.raises(PermissionError):
        service.require_business_owner("token")
    sessions.assert_not_called()


def test_owner_credentials_cannot_create_or_access_a_customer():
    identity = VerifiedIdentity(uuid4(), "owner@example.test", "aal2", frozenset({"password", "totp"}))
    sessions = Mock()
    service = AuthenticationService(sessions, Mock(return_value=identity))
    with pytest.raises(PermissionError):
        service.complete_customer_sign_in("token", name="Alex")
    with pytest.raises(PermissionError):
        service.require_customer("token")
    sessions.assert_not_called()
