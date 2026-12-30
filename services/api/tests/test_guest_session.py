from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from secrets import token_urlsafe
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.services.conversation_service import ConversationService
from backend_core.services.guest_session_service import GuestSessionAccess, GuestSessionService
from src.app import create_app
from src.config import GuestSessionConfig


@pytest.fixture(autouse=True)
def guest_environment(monkeypatch):
    for key in (
        "DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER",
        "GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "GUEST_SESSION_COOKIE_SECURE",
    ):
        monkeypatch.delenv(key, raising=False)


def test_guest_and_conversation_services_only_require_a_database(monkeypatch):
    assert "conversation_service" not in create_app().extensions
    assert GuestSessionConfig.from_env().idle_timeout_seconds == 86400
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/postgres")
    monkeypatch.setenv("GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "900")
    app = create_app()
    assert isinstance(app.extensions["guest_session_service"], GuestSessionService)
    assert isinstance(app.extensions["conversation_service"], ConversationService)
    assert "supabase_auth_client" not in app.extensions
    assert GuestSessionConfig.from_env().idle_timeout_seconds == 900


@pytest.mark.parametrize("setting, value", [
    ("GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "0"),
    ("GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "-1"),
    ("GUEST_SESSION_IDLE_TIMEOUT_SECONDS", "later"),
    ("GUEST_SESSION_COOKIE_SECURE", "sometimes"),
])
def test_invalid_guest_settings_fail_at_startup(monkeypatch, setting, value):
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError):
        create_app()


@pytest.mark.parametrize("local", [False, True])
def test_start_renew_and_end_guest_session_using_only_the_cookie(monkeypatch, local):
    if local:
        monkeypatch.setenv("GUEST_SESSION_COOKIE_SECURE", "false")
    app = create_app()
    service = Mock(spec=GuestSessionService)
    app.extensions["guest_session_service"] = service
    client = app.test_client()
    base = "http://localhost" if local else "https://localhost"
    name = "neatjoy_guest" if local else "__Host-neatjoy_guest"
    token = token_urlsafe(32)
    guest_id = uuid4()
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    for previous_token in (None, token):
        service.start_session.return_value = GuestSessionAccess(guest_id, expiry, token)
        response = client.post("/guest-session", base_url=base, json={"guest_token": "ignored"})
        service.start_session.assert_called_with(previous_token)
        assert response.status_code == 204 and response.data == b""
        assert response.headers["Cache-Control"] == "no-store"
        cookie = SimpleCookie(response.headers["Set-Cookie"])[name]
        assert cookie.value == token
        assert cookie["httponly"] and cookie["samesite"] == "Lax"
        assert bool(cookie["secure"]) == (not local)
        assert cookie["path"] == "/" and not cookie["domain"]
        assert parsedate_to_datetime(cookie["expires"]) == expiry
        expiry += timedelta(hours=1)

    response = client.delete("/guest-session", base_url=base)
    service.revoke_session.assert_called_once_with(token)
    assert response.status_code == 204
    assert "Max-Age=0" in response.headers["Set-Cookie"]
    assert client.get_cookie(name) is None


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_cross_site_requests_cannot_replace_or_revoke_guest_access(method):
    app = create_app()
    service = Mock(spec=GuestSessionService)
    app.extensions["guest_session_service"] = service
    response = app.test_client().open("/guest-session", method=method, headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403 and "Set-Cookie" not in response.headers
    assert response.json == {"code": "forbidden", "error": "Forbidden"}
    assert not service.mock_calls


def test_database_failure_keeps_credentials_out_of_response_and_logs(caplog):
    app = create_app()
    client = app.test_client()
    assert client.post("/guest-session").status_code == 503
    service = Mock(spec=GuestSessionService)
    app.extensions["guest_session_service"] = service
    service.start_session.side_effect = SQLAlchemyError("private database error")
    response = client.post("/guest-session")
    assert response.status_code == 503 and "Set-Cookie" not in response.headers
    assert response.json == {"code": "service_unavailable", "error": "Service Unavailable"}
    assert "private database error" not in caplog.text + response.text
