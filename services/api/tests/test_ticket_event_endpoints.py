"""Authenticated, unbuffered Flask streams for individual customers and owners."""

from contextlib import closing
from time import time
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from flask import has_request_context
from sqlalchemy.exc import SQLAlchemyError

from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.authentication import AccountAccess
from backend_core.schemas.queue_message import ApprovalRequest
from backend_core.services.authentication_service import AuthenticationService
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable
from src.services import ticket_event_service
from src.services.ticket_events import ticket_updated


AUTH = {"Authorization": "Bearer verified-token", "Accept": "text/event-stream"}
SYNC = b'event: sync\ndata: {"schema_version":1}\n\n'


@pytest.fixture(params=["customer", "owner"])
def role(request):
    return request.param


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "1")
    monkeypatch.setenv("SSE_CONNECTION_TIMEOUT_SECONDS", "60")
    app = create_app()
    app.testing = True
    app.extensions["authentication_service"] = Mock(spec=AuthenticationService)
    events = app.extensions["ticket_event_service"]
    client = app.test_client()
    client.set_cookie("__Host-neatjoy_guest", "guest-cookie")
    yield client
    assert not events._connections
    app.extensions["database_engine"].dispose()


@pytest.fixture
def verify(client, role):
    auth = client.application.extensions["authentication_service"]
    check = auth.require_customer_access if role == "customer" else auth.require_business_owner_access
    check.return_value = AccountAccess(uuid4(), int(time()) + 300)
    return check


def test_stream_only_delivers_for_the_verified_account_and_role(client, role, verify):
    app = client.application
    account_id = verify.return_value.id
    other_id = uuid4()
    other_role = "owner" if role == "customer" else "customer"
    headers = {**AUTH, "X-Customer-ID": str(other_id), "X-Business-Owner-ID": str(other_id), "X-Role": other_role}
    with closing(client.get(f"/events/{role}", headers=headers, buffered=False)) as response:
        assert response.status_code == 200 and response.is_streamed
        assert response.mimetype == "text/event-stream"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Accel-Buffering"] == "no"
        assert "Content-Length" not in response.headers and "Set-Cookie" not in response.headers
        assert not has_request_context()
        assert next(response.response) == SYNC
        for target in (
            TicketRecipient(role, other_id), TicketRecipient(other_role, account_id), TicketRecipient(role, account_id),
        ):
            message = ApprovalRequest(
                schema_version=1, message_type="approval_request", ticket_id=uuid4(), approval_id=uuid4(),
            )
            ticket_updated.send(app, recipient=target, message=message)
        data = message.model_dump_json(exclude={"message_type"})
        assert next(response.response) == f"event: approval_request\ndata: {data}\n\n".encode()
    verify.assert_called_once_with("verified-token")


def test_reconnect_rechecks_access_and_gets_a_fresh_sync(client, role, verify):
    for _ in range(2):
        with closing(client.get(f"/events/{role}", headers={**AUTH, "Last-Event-ID": "old"})) as response:
            assert next(response.response) == SYNC
        assert not client.application.extensions["ticket_event_service"]._connections
    verify.side_effect = PermissionError()
    assert client.get(f"/events/{role}", headers=AUTH).status_code == 403
    assert verify.call_args_list == [call("verified-token")] * 3


def test_stream_stops_at_token_expiry_even_with_pending_events(client, role, verify, monkeypatch):
    now = int(time())
    verify.return_value = AccountAccess(uuid4(), now + 5)
    clock = Mock(return_value=0)
    monkeypatch.setattr(ticket_event_service, "monotonic", clock)
    with closing(client.get(f"/events/{role}", headers=AUTH, buffered=False)) as response:
        assert next(response.response) == SYNC
        target = TicketRecipient(role, verify.return_value.id)
        message = ApprovalRequest(
            schema_version=1, message_type="approval_request", ticket_id=uuid4(), approval_id=uuid4(),
        )
        ticket_updated.send(client.application, recipient=target, message=message)
        clock.return_value = 5
        assert next(response.response, None) is None
    verify.return_value = AccountAccess(uuid4(), now)
    assert client.get(f"/events/{role}", headers=AUTH).status_code == 401


def test_stream_rejects_guest_cookies_query_credentials_and_cross_site_requests(client, role, verify):
    path = f"/events/{role}"
    for url, headers, status in [
        (path, {}, 401),
        (path + "?access_token=untrusted", {}, 401),
        (path, {"Authorization": "Basic token"}, 401),
        (path, {**AUTH, "Sec-Fetch-Site": "cross-site"}, 403),
    ]:
        response = client.get(url, headers=headers)
        assert response.status_code == status and response.is_json
        assert "Set-Cookie" not in response.headers
    verify.assert_not_called()


def test_stream_rejects_filters_bodies_and_incompatible_formats(client, role, verify):
    path = f"/events/{role}"
    assert client.get(path + "?customer_id=other", headers=AUTH).status_code == 400
    assert client.get(path + "?access_token=other", headers=AUTH).status_code == 400
    assert client.get(path, headers=AUTH, json={}).status_code == 400
    for accept in ("application/json", "text/event-stream;q=0, */*;q=1"):
        response = client.get(path, headers={**AUTH, "Accept": accept})
        assert response.status_code == 406 and response.is_json
    assert client.post(path, headers=AUTH).status_code == 405
    assert client.head(path, headers=AUTH).status_code == 200


@pytest.mark.parametrize("error, status", [
    (InvalidAccessToken, 401), (PermissionError, 403), (SupabaseAuthUnavailable, 503), (SQLAlchemyError, 503),
])
def test_stream_authentication_errors_return_safe_json(client, role, verify, error, status, caplog):
    verify.side_effect = error("private verified-token")
    response = client.get(f"/events/{role}", headers=AUTH)
    assert response.status_code == status and response.is_json
    assert "verified-token" not in response.text + caplog.text
    assert response.headers["Cache-Control"] == "no-store"
    verify.assert_called_once_with("verified-token")


def test_missing_stream_service_is_unavailable(client, role, verify, monkeypatch):
    monkeypatch.delitem(client.application.extensions, "ticket_event_service")
    response = client.get(f"/events/{role}", headers=AUTH)
    assert response.status_code == 503 and response.is_json
