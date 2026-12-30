"""Identity lookups and first sign-in against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from backend_core.db.models import BusinessOwner, Customer
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.repositories.customer import CustomerEmailConflict, CustomerRepository
from backend_core.schemas.authentication import VerifiedIdentity


@pytest.fixture
def identity():
    return VerifiedIdentity(uuid4(), f"{uuid4()}@example.test", "aal1", frozenset({"otp"}))


def test_first_sign_in_creates_one_customer_and_replays_preserve_profile(db_session, identity):
    customers = CustomerRepository(db_session)
    with db_session.begin():
        assert customers.get_by_auth_user_id(identity.auth_user_id) is None
        customer = customers.get_or_create(identity, name="  Alex  ")
        customer_id = customer.id
        assert customer.auth_user_id == identity.auth_user_id
        assert customer.email == identity.email
        assert customer.name == "Alex"
        assert BusinessOwnerRepository(db_session).get_active_by_auth_user_id(identity.auth_user_id) is None

    with db_session.begin():
        assert customers.get_or_create(identity).id == customer_id
        retry = customers.get_or_create(identity, name="Another name")
        assert retry.id == customer_id
        assert retry.name == "Alex"


@pytest.mark.parametrize("name", [None, "", " \t "])
def test_new_customer_requires_name(db_session, identity, name):
    with db_session.begin():
        customers = CustomerRepository(db_session)
        with pytest.raises(ValueError, match="name is required"):
            customers.get_or_create(identity, name=name)
        assert customers.get_by_auth_user_id(identity.auth_user_id) is None


def test_email_match_cannot_reassign_a_customer(db_session, identity):
    other = replace(identity, auth_user_id=uuid4(), email=identity.email.upper())
    with db_session.begin():
        customers = CustomerRepository(db_session)
        original = customers.get_or_create(identity, name="Alex")
        with pytest.raises(CustomerEmailConflict):
            customers.get_or_create(other, name="Sam")
        assert customers.get_by_auth_user_id(other.auth_user_id) is None
        assert customers.get_by_auth_user_id(identity.auth_user_id) is original


def test_customer_creation_uses_callers_transaction(db_session, identity):
    customers = CustomerRepository(db_session)
    with pytest.raises(RuntimeError, match="active transaction"):
        customers.get_or_create(identity, name="Alex")
    db_session.begin()
    customers.get_or_create(identity, name="Alex")
    db_session.rollback()
    with db_session.begin():
        assert customers.get_by_auth_user_id(identity.auth_user_id) is None


def test_concurrent_first_sign_ins_return_the_same_customer(fresh_postgres_engine, identity):
    ready = Barrier(2, timeout=10)

    def sign_in():
        with Session(fresh_postgres_engine) as session, session.begin():
            ready.wait()
            return CustomerRepository(session).get_or_create(identity, name="Alex").id

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(sign_in) for _ in range(2)]
        first, second = [call.result() for call in calls]
    with Session(fresh_postgres_engine) as session:
        assert first == second == session.scalars(select(Customer.id)).one()


def test_owner_lookup_rechecks_active_status(fresh_postgres_engine):
    # Only the disposable cluster shares its temporary password across test roles.
    migrator = create_engine(fresh_postgres_engine.url.set(username="neatjoy_migrator"))
    auth_user_id = uuid4()
    try:
        with Session(migrator) as admin, Session(fresh_postgres_engine) as session:
            with admin.begin():
                owner = BusinessOwner(auth_user_id=auth_user_id, is_active=True)
                admin.add(owner)
                admin.flush()
                owner_id = owner.id

            owners = BusinessOwnerRepository(session)
            with session.begin():
                assert owners.get_active_by_auth_user_id(uuid4()) is None
                active = owners.get_active_by_auth_user_id(auth_user_id)
                assert active.id == owner_id
                assert CustomerRepository(session).get_by_auth_user_id(auth_user_id) is None

                with admin.begin():
                    owner.is_active = False
                    # The repository must also filter inactive owners when RLS is bypassed.
                    assert BusinessOwnerRepository(admin).get_active_by_auth_user_id(auth_user_id) is None
                assert owners.get_active_by_auth_user_id(auth_user_id) is None
    finally:
        migrator.dispose()
