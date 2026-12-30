from secrets import token_urlsafe
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.guest_session_service import GuestSessionService
from src.access import Access
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable


AUTH = {"Authorization": "Bearer verified-token"}
CUSTOMER = "/test/customer"
OWNER = "/test/owner"


@pytest.fixture
def auth():
    service = Mock(spec=AuthenticationService)
    service.require_customer.return_value = uuid4()
    service.require_business_owner.return_value = uuid4()
    return service


@pytest.fixture
def client(monkeypatch, auth):
    for key in ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GUEST_SESSION_COOKIE_SECURE", "true")
    app = create_app()
    app.testing = True
    app.extensions["authentication_service"] = auth
    app.extensions["guest_session_service"] = Mock(spec=GuestSessionService)

    @app.get(CUSTOMER + "/<uuid:record_id>")
    @Access.customer_required
    def customer(record_id: UUID, *, customer_id: UUID):
        return {"record": str(record_id), "actor": str(customer_id)}

    @app.get(OWNER)
    @Access.business_owner_required
    def owner(*, business_owner_id: UUID):
        return {"actor": str(business_owner_id)}

    client = app.test_client()
    client.set_cookie("__Host-neatjoy_guest", token_urlsafe(32))
    return client


def test_customer_id_comes_from_authentication_and_is_separate_from_route_data(client, auth):
    record_id = uuid4()
    headers = {**AUTH, "X-Customer-ID": str(uuid4()), "X-Role": "owner"}
    response = client.get(f"{CUSTOMER}/{record_id}?customer_id={uuid4()}", headers=headers)
    assert response.status_code == 200
    assert response.json == {"record": str(record_id), "actor": str(auth.require_customer.return_value)}
    assert auth.mock_calls == [call.require_customer("verified-token")]
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers
    assert not client.application.extensions["guest_session_service"].mock_calls


def test_business_owner_is_rechecked_on_each_request(client, auth):
    owner_id = uuid4()
    auth.require_business_owner.side_effect = [owner_id, PermissionError("inactive owner")]
    headers = {**AUTH, "X-Role": "owner", "X-Business-Owner-ID": str(uuid4())}
    first = client.get(OWNER, headers=headers)
    assert first.status_code == 200 and first.json == {"actor": str(owner_id)}
    second = client.get(OWNER, headers=headers)
    assert second.status_code == 403 and second.json == {"code": "forbidden", "error": "Forbidden"}
    assert auth.mock_calls == [call.require_business_owner("verified-token")] * 2
    assert not client.application.extensions["guest_session_service"].mock_calls


@pytest.mark.parametrize("path", [f"{CUSTOMER}/{uuid4()}", OWNER])
@pytest.mark.parametrize("headers, status", [
    ({}, 401),
    ({"X-Role": "owner", "X-Customer-ID": str(uuid4())}, 401),
    ({"Authorization": "Basic token"}, 401),
    ({"Authorization": "Bearer multiple tokens"}, 401),
    ({**AUTH, "Sec-Fetch-Site": "cross-site"}, 403),
])
def test_protected_views_reject_invalid_requests_without_resolving_a_guest(client, auth, path, headers, status):
    response = client.get(path, headers=headers)
    assert response.status_code == status and response.is_json
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers
    assert not auth.mock_calls
    assert not client.application.extensions["guest_session_service"].mock_calls


@pytest.mark.parametrize("path", [f"{CUSTOMER}/{uuid4()}", OWNER])
@pytest.mark.parametrize("error, status", [
    (InvalidAccessToken, 401), (PermissionError, 403), (SupabaseAuthUnavailable, 503), (SQLAlchemyError, 503),
])
def test_access_failures_never_try_another_role_or_expose_credentials(client, auth, path, error, status, caplog):
    failure = error("private details verified-token")
    auth.require_customer.side_effect = auth.require_business_owner.side_effect = failure
    response = client.get(path, headers=AUTH)
    assert response.status_code == status and response.is_json
    assert response.headers["Cache-Control"] == "no-store"
    assert "private details" not in response.text + caplog.text
    assert "verified-token" not in response.text + caplog.text
    assert len(auth.mock_calls) == 1
    assert not client.application.extensions["guest_session_service"].mock_calls


def test_missing_auth_service_does_not_grant_access(client):
    del client.application.extensions["authentication_service"]
    assert client.get(OWNER, headers=AUTH).status_code == 503


def test_public_health_and_automatic_options_do_not_require_authentication(client, auth):
    assert client.get("/health").status_code == 200
    assert client.options(OWNER).status_code == 200
    assert client.options("/conversations").status_code == 200
    assert not auth.mock_calls
    assert not client.application.extensions["guest_session_service"].mock_calls
