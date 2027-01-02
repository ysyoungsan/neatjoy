import base64
import json
import time
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from backend_core.database import Database
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.services.authentication_service import AuthenticationService
from src.app import create_app
from src.clients.supabase_auth_client import (
    InvalidAccessToken,
    SupabaseAuthClient,
    SupabaseAuthUnavailable,
)
from src.config import SupabaseAuthConfig


URL = "http://supabase-gateway:8000"
ISSUER = "http://127.0.0.1:55321/auth/v1"
USER_ID = uuid4()
USER = {
    "id": str(USER_ID),
    "email": "customer@example.test",
    "email_confirmed_at": "2026-01-01T00:00:00Z",
    "is_anonymous": False,
    "user_metadata": {"owner": True, "aal": "aal2"},
}


def token(**overrides):
    """Only the mock Auth server accepts these synthetic tokens."""
    claims = {
        "sub": str(USER_ID), "iss": ISSUER, "exp": int(time.time()) + 300,
        "role": "authenticated", "aud": "authenticated", "is_anonymous": False,
        "aal": "aal1", "amr": [{"method": "otp"}],
        **overrides,
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.signature"


@pytest.fixture
def provider():
    return Mock(return_value=httpx.Response(200, json=USER))


@pytest.fixture
def client(monkeypatch, provider):
    monkeypatch.setenv("SUPABASE_URL", URL)
    monkeypatch.setenv("SUPABASE_ANON_KEY", "test-key")
    monkeypatch.setenv("SUPABASE_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("SUPABASE_AUTH_TIMEOUT_SECONDS", "3")
    auth = SupabaseAuthClient(SupabaseAuthConfig.from_env(), transport=httpx.MockTransport(provider))
    try:
        yield auth
    finally:
        auth.close()


def test_verified_email_identity_uses_one_request_and_ignores_user_metadata(client, provider):
    expires_at = int(time.time()) + 120
    access_token = token(exp=expires_at)
    identity = client.verify_token(access_token)

    assert identity == VerifiedIdentity(USER_ID, USER["email"], "aal1", frozenset({"otp"}), expires_at)
    provider.assert_called_once()
    request = provider.call_args.args[0]
    assert request.method == "GET" and str(request.url) == f"{URL}/auth/v1/user"
    assert request.headers["apikey"] == "test-key"
    assert request.headers["Authorization"] == f"Bearer {access_token}"
    assert request.extensions["timeout"]["read"] == 3


def test_verification_is_scoped_to_the_current_session(client, provider):
    owner_id = uuid4()
    expires_at = int(time.time()) + 60
    owner = token(sub=str(owner_id), aal="aal2", amr=[{"method": "totp"}, {"method": "password"}], exp=expires_at)
    customer = token()
    provider.side_effect = [
        httpx.Response(
            200, json={**USER, "id": str(owner_id), "email": "owner@example.test"},
            headers={"Set-Cookie": "owner_session=test; Path=/"},
        ),
        httpx.Response(200, json=USER),
    ]
    assert client.verify_token(owner) == VerifiedIdentity(
        owner_id, "owner@example.test", "aal2", frozenset({"password", "totp"}), expires_at,
    )
    assert client.verify_token(customer).authentication_methods == {"otp"}
    assert "Cookie" not in provider.call_args.args[0].headers
    assert [call.args[0].headers["Authorization"] for call in provider.call_args_list] == [
        f"Bearer {owner}", f"Bearer {customer}",
    ]


@pytest.mark.parametrize("value", [
    None, "", "malformed", "a.b.c\r\nX: bad",
    pytest.param("a." + "b" * 16384 + ".c", id="oversized"),
])
def test_rejects_invalid_input_before_sending(client, provider, value):
    with pytest.raises(InvalidAccessToken):
        client.verify_token(value)
    provider.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 403])
def test_local_claims_cannot_override_rejection(client, provider, status):
    provider.return_value = httpx.Response(status, json={"message": "private error"})
    with pytest.raises(InvalidAccessToken) as error:
        client.verify_token(token(aal="aal2"))
    assert "private error" not in str(error.value)


@pytest.mark.parametrize("claims", [
    {"sub": str(uuid4())}, {"exp": 1}, {"iss": "https://another.example.test/auth/v1"},
    {"aud": "other"}, {"role": "service_role"}, {"is_anonymous": True},
    {"aal": "invalid"}, {"amr": []}, {"amr": ["totp"]},
])
def test_rejects_invalid_session_claims(client, claims):
    with pytest.raises(InvalidAccessToken):
        client.verify_token(token(**claims))


def test_rejects_unreadable_claims_even_on_success(client):
    with pytest.raises(InvalidAccessToken):
        client.verify_token("header.a.signature")


@pytest.mark.parametrize("overrides", [{"email": None}, {"email_confirmed_at": None}, {"is_anonymous": True}])
def test_requires_confirmed_non_anonymous_email(client, provider, overrides):
    provider.return_value = httpx.Response(200, json={**USER, **overrides})
    with pytest.raises(InvalidAccessToken):
        client.verify_token(token())


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://elsewhere.example.test"}),
    httpx.Response(429), httpx.Response(500), httpx.Response(200, content=b"bad json"),
    httpx.Response(200, json={**USER, "id": "bad uuid"}),
    httpx.Response(200, json={**USER, "extra": "x" * 65536}),
    httpx.ReadTimeout("private error"),
])
def test_provider_failures_are_distinct_and_safe(client, provider, response):
    provider.side_effect = [response]
    with pytest.raises(SupabaseAuthUnavailable) as error:
        client.verify_token(token())
    provider.assert_called_once()
    assert "private error" not in str(error.value)


def test_flask_factory_registers_auth_only_when_configured(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for key in ("SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER", "SUPABASE_AUTH_TIMEOUT_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    app = create_app()
    assert "supabase_auth_client" not in app.extensions
    assert "authentication_service" not in app.extensions
    assert app.test_client().get("/health").status_code == 200

    monkeypatch.setenv("SUPABASE_URL", "https://project.example.test/")
    with pytest.raises(ValueError, match="SUPABASE_ANON_KEY"):
        create_app()
    monkeypatch.setenv("SUPABASE_ANON_KEY", "test-key")
    assert str(SupabaseAuthConfig.from_env().issuer) == "https://project.example.test/auth/v1"
    app = create_app()
    assert "authentication_service" not in app.extensions
    configured = app.extensions["supabase_auth_client"]
    assert isinstance(configured, SupabaseAuthClient)
    configured.close()

    monkeypatch.setenv("SUPABASE_AUTH_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValueError):
        create_app()


@pytest.mark.parametrize("status, error", [(401, InvalidAccessToken), (503, SupabaseAuthUnavailable)])
def test_authentication_service_verifies_before_opening_a_session(monkeypatch, client, provider, status, error):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/postgres")
    monkeypatch.setattr("src.app.SupabaseAuthClient", Mock(return_value=client))
    sessions = Mock()
    monkeypatch.setattr(Database, "session", sessions)
    provider.return_value = httpx.Response(status)
    app = create_app()
    service = app.extensions["authentication_service"]
    assert isinstance(service, AuthenticationService)
    with pytest.raises(error):
        service.complete_customer_sign_in(token(), name="Alex", guest_token="guest")
    provider.assert_called_once()
    sessions.assert_not_called()
