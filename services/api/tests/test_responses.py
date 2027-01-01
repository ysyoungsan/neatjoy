from unittest.mock import Mock

import pytest
from flask import abort
from sqlalchemy.exc import SQLAlchemyError

from backend_core.database import Database
from src.app import create_app


@pytest.fixture
def client(monkeypatch):
    for key in ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    app = create_app()
    app.testing = True
    return app.test_client()


def test_health_and_readiness_keep_their_success_shape(client, monkeypatch):
    check = Mock()
    monkeypatch.setattr(Database, "check", check)
    client.application.extensions["database_engine"] = Mock()
    for path in ("/health", "/ready"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json == {"status": "ok", "service": "API Service"}
        assert response.headers["Cache-Control"] == "no-store"
    check.assert_called_once_with()


def test_unavailable_readiness_is_the_same_for_missing_and_failed_connections(client, monkeypatch, caplog):
    missing = client.get("/ready")
    client.application.extensions["database_engine"] = Mock()
    monkeypatch.setattr(Database, "check", Mock(side_effect=SQLAlchemyError("private connection details")))
    failed = client.get("/ready")
    for response in (missing, failed):
        assert response.status_code == 503
        assert response.json == {"code": "service_unavailable", "error": "Service Unavailable"}
        assert response.headers["Cache-Control"] == "no-store"
    assert "private connection details" not in caplog.text
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("path", ["/unknown", "/conversations/invalid-uuid/messages"])
def test_unmatched_routes_use_json_even_when_the_caller_requests_html(client, path):
    response = client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert response.json == {"code": "not_found", "error": "Not Found"}
    assert response.headers["Cache-Control"] == "no-store"


def test_wrong_method_preserves_allowed_methods(client):
    response = client.get("/guest-session")
    assert response.status_code == 405
    assert response.json == {"code": "method_not_allowed", "error": "Method Not Allowed"}
    assert {"POST", "DELETE"} <= set(response.headers["Allow"].split(", "))


def test_http_exception_description_is_not_exposed(client):
    @client.application.get("/test/bad-request")
    def invalid():
        abort(400, description="private validation details")

    response = client.get("/test/bad-request")
    assert response.status_code == 400
    assert response.json == {"code": "bad_request", "error": "Bad Request"}


def test_head_responses_have_no_body(client):
    assert client.head("/health").data == b""
    response = client.head("/unknown")
    assert response.status_code == 404 and response.data == b""
