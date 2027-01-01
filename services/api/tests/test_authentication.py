from http.cookies import SimpleCookie
from secrets import token_urlsafe
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.repositories.customer import CustomerEmailConflict, CustomerNameRequired
from backend_core.services.authentication_service import AuthenticationService
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable


SIGN_IN = "/auth/customer/sign-in/complete"
AUTH = {"Authorization": "Bearer customer-token"}
COOKIE = "__Host-neatjoy_guest"


@pytest.fixture
def auth():
    service = Mock(spec=AuthenticationService)
    service.complete_customer_sign_in.return_value = uuid4()
    return service


@pytest.fixture
def client(monkeypatch, auth):
    for key in ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GUEST_SESSION_COOKIE_SECURE", "true")
    app = create_app()
    app.testing = True
    app.extensions["authentication_service"] = auth
    return app.test_client()


@pytest.mark.parametrize("secure", [True, False])
def test_sign_in_uses_only_the_guest_cookie_and_clears_it_after_success(client, auth, secure):
    client.application.config["GUEST_SESSION_COOKIE_SECURE"] = secure
    name = COOKIE if secure else "neatjoy_guest"
    token = token_urlsafe(32)
    client.set_cookie(name, token)
    response = client.post(SIGN_IN, headers=AUTH, json={"name": "  Alex  "})
    assert response.status_code == 200
    assert response.json == {"customer_id": str(auth.complete_customer_sign_in.return_value)}
    assert response.headers["Cache-Control"] == "no-store"
    deleted = SimpleCookie(response.headers["Set-Cookie"])[name]
    assert deleted["max-age"] == "0" and deleted["path"] == "/"
    assert deleted["httponly"] and deleted["samesite"] == "Lax" and bool(deleted["secure"]) == secure
    assert client.get_cookie(name) is None

    retry = client.post(SIGN_IN, headers=AUTH)
    assert retry.status_code == 200 and retry.json == response.json
    assert "Set-Cookie" not in retry.headers
    assert auth.mock_calls == [
        call.complete_customer_sign_in("customer-token", name="Alex", guest_token=token),
        call.complete_customer_sign_in("customer-token", name=None, guest_token=None),
    ]


def test_new_customer_can_supply_a_name_without_losing_the_guest_session(client, auth):
    token = token_urlsafe(32)
    client.set_cookie(COOKIE, token)
    auth.complete_customer_sign_in.side_effect = [CustomerNameRequired(), uuid4()]
    missing = client.post(SIGN_IN, headers=AUTH, json={})
    assert missing.status_code == 400 and missing.json == {"code": "name_required", "error": "Name required"}
    assert "Set-Cookie" not in missing.headers and client.get_cookie(COOKIE).value == token
    completed = client.post(SIGN_IN, headers=AUTH, json={"name": "Alex"})
    assert completed.status_code == 200 and client.get_cookie(COOKIE) is None
    assert auth.mock_calls == [
        call.complete_customer_sign_in("customer-token", name=None, guest_token=token),
        call.complete_customer_sign_in("customer-token", name="Alex", guest_token=token),
    ]


@pytest.mark.parametrize("error, status", [
    (InvalidAccessToken, 401), (PermissionError, 403), (CustomerEmailConflict, 409),
    (SupabaseAuthUnavailable, 503), (SQLAlchemyError, 503),
])
def test_failed_sign_in_preserves_the_cookie_and_hides_private_details(client, auth, error, status, caplog):
    token = token_urlsafe(32)
    client.set_cookie(COOKIE, token)
    auth.complete_customer_sign_in.side_effect = error(f"private failure {token} customer-token")
    response = client.post(SIGN_IN, headers=AUTH, json={"name": "Alex"})
    assert response.status_code == status and response.is_json
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers and client.get_cookie(COOKIE).value == token
    for private in ("private failure", token, "customer-token"):
        assert private not in response.text + caplog.text


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": ""}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"},
    {"Authorization": "Bearer two tokens"}, {"X-Customer-ID": str(uuid4())},
])
def test_guest_cookie_alone_or_invalid_bearer_header_cannot_complete_sign_in(client, auth, headers):
    client.set_cookie(COOKIE, token_urlsafe(32))
    response = client.post(SIGN_IN, headers=headers)
    assert response.status_code == 401 and "Set-Cookie" not in response.headers
    assert not auth.mock_calls


@pytest.mark.parametrize("body", [
    {"name": "  "}, {"name": 7}, {"name": "bad\x00name"}, ["Alex"],
    {"guest_token": "forged"}, {"guest_session_id": str(uuid4())}, {"customer_id": str(uuid4())},
    {"email": "someone@example.test"}, {"role": "owner"}, {"access_token": "forged"},
])
def test_sign_in_rejects_invalid_names_and_caller_supplied_credentials(client, auth, body):
    response = client.post(SIGN_IN, headers=AUTH, json=body)
    assert response.status_code == 400 and response.json == {"code": "bad_request", "error": "Bad Request"}
    assert not auth.mock_calls


def test_sign_in_rejects_cross_site_requests_and_malformed_input_before_verification(client, auth):
    assert client.post(SIGN_IN, headers={**AUTH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post(SIGN_IN + "?guest_token=forged", headers=AUTH).status_code == 400
    assert client.post(SIGN_IN, headers=AUTH, data="{", content_type="application/json").status_code == 400
    assert client.post(SIGN_IN, headers=AUTH, data={"name": "Alex"}).status_code == 415
    limit = client.application.config["SIGN_IN_MAX_REQUEST_BYTES"]
    assert client.post(SIGN_IN, headers=AUTH, json={"name": "x" * limit}).status_code == 413
    assert not auth.mock_calls


def test_sign_in_requires_configured_authentication(client):
    del client.application.extensions["authentication_service"]
    response = client.post(SIGN_IN, headers=AUTH)
    assert response.status_code == 503 and "Set-Cookie" not in response.headers
