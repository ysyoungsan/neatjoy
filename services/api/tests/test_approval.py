from secrets import token_urlsafe
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.repositories.approval import ApprovalConflict, ApprovalNotFound
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.approval import PendingOwnerReviews, PendingQuotes
from backend_core.services.approval_service import ApprovalResult, ApprovalService
from backend_core.services.authentication_service import AuthenticationService
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken
from src.services.ticket_event_service import TicketEventService


TICKET_ID, APPROVAL_ID, QUOTE_ID = uuid4(), uuid4(), uuid4()
OWNER = f"/tickets/{TICKET_ID}/owner-reviews/{APPROVAL_ID}/decision"
CUSTOMER = f"/tickets/{TICKET_ID}/quotes/{QUOTE_ID}/approvals/{APPROVAL_ID}/decision"
REVIEWS = "/owner-reviews/pending"
QUOTES = "/quotes/pending"
AUTH = {"Authorization": "Bearer verified-token"}
BODY = {"decision": "approved"}


@pytest.fixture
def client(monkeypatch):
    for key in ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GUEST_SESSION_COOKIE_SECURE", "true")
    app = create_app()
    app.testing = True
    auth = Mock(spec=AuthenticationService)
    auth.require_business_owner.return_value = uuid4()
    auth.require_customer.return_value = uuid4()
    app.extensions.update(authentication_service=auth, approval_service=Mock(spec=ApprovalService))
    app.extensions["ticket_event_service"] = Mock(spec=TicketEventService)
    client = app.test_client()
    client.set_cookie("__Host-neatjoy_guest", token_urlsafe(32))
    return client


def test_factory_registers_approval_service_with_the_database(client, monkeypatch):
    assert "approval_service" not in create_app().extensions
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/postgres")
    app = create_app()
    assert isinstance(app.extensions["approval_service"], ApprovalService)
    app.extensions["database_engine"].dispose()


@pytest.mark.parametrize("path", [REVIEWS, QUOTES])
def test_pending_list_uses_verified_identity_and_ticket_filter(client, path):
    auth = client.application.extensions["authentication_service"]
    approvals = client.application.extensions["approval_service"]
    page = dict(ticket_id=TICKET_ID, limit=5, offset=2)
    if path == REVIEWS:
        expected = PendingOwnerReviews(reviews=[], next_offset=None)
        approvals.pending_owner_reviews.return_value = expected
        verify = call.require_business_owner("verified-token")
        read = call.pending_owner_reviews(owner_id=auth.require_business_owner.return_value, **page)
    else:
        expected = PendingQuotes(quotes=[], next_offset=None)
        approvals.pending_quotes.return_value = expected
        verify = call.require_customer("verified-token")
        read = call.pending_quotes(customer_id=auth.require_customer.return_value, **page)
    response = client.get(path, headers={**AUTH, "X-Customer-ID": str(uuid4())}, query_string=page)
    assert response.status_code == 200 and response.json == expected.model_dump(mode="json")
    assert response.headers["Cache-Control"] == "no-store" and "Set-Cookie" not in response.headers
    assert auth.mock_calls == [verify] and approvals.mock_calls == [read]


@pytest.mark.parametrize("path", [REVIEWS, QUOTES])
def test_pending_list_rejects_guest_wrong_role_and_cross_site_access(client, path):
    auth = client.application.extensions["authentication_service"]
    assert client.get(path).status_code == 401
    assert client.get(path, headers={**AUTH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not auth.mock_calls
    verify = auth.require_business_owner if path == REVIEWS else auth.require_customer
    verify.side_effect = [InvalidAccessToken(), PermissionError()]
    assert client.get(path, headers=AUTH).status_code == 401
    assert client.get(path, headers=AUTH).status_code == 403
    assert not client.application.extensions["approval_service"].mock_calls


@pytest.mark.parametrize("path", [REVIEWS, QUOTES])
def test_pending_lists_reject_untrusted_filters_and_bodies(client, path):
    for query in (
        "ticket_id=bad", f"ticket_id={TICKET_ID}&ticket_id={TICKET_ID}", "offset=-1", "limit=0", "limit=101",
        "limit=1&limit=2", "offset=1.0", f"owner_id={uuid4()}", f"customer_id={uuid4()}", "decision=approved",
    ):
        response = client.get(f"{path}?{query}", headers=AUTH)
        assert response.status_code == 400 and response.json["code"] == "bad_request"
    assert client.get(path, json={}, headers=AUTH).status_code == 400
    assert not client.application.extensions["approval_service"].mock_calls


@pytest.mark.parametrize("path", [REVIEWS, QUOTES])
def test_pending_list_dependency_errors_are_safe(client, path, caplog):
    approvals = client.application.extensions["approval_service"]
    read = approvals.pending_owner_reviews if path == REVIEWS else approvals.pending_quotes
    read.side_effect = SQLAlchemyError("private approval details")
    response = client.get(path, headers=AUTH)
    assert response.status_code == 503 and response.json["code"] == "service_unavailable"
    assert "private approval details" not in response.text + caplog.text
    del client.application.extensions["approval_service"]
    assert client.get(path, headers=AUTH).status_code == 503


@pytest.mark.parametrize("path", [OWNER, CUSTOMER])
@pytest.mark.parametrize("decision", ["approved", "declined"])
def test_decision_and_replay_use_verified_identity_and_exact_target(client, path, decision):
    auth = client.application.extensions["authentication_service"]
    approvals = client.application.extensions["approval_service"]
    results = [ApprovalResult(APPROVAL_ID, decision, new_decision=True), ApprovalResult(APPROVAL_ID, decision)]
    if path == OWNER:
        approvals.record_owner_decision.side_effect = results
        recipient = TicketRecipient("owner", auth.require_business_owner.return_value)
        verify = call.require_business_owner("verified-token")
        record = call.record_owner_decision(
            ticket_id=TICKET_ID, approval_id=APPROVAL_ID, decision=decision,
            owner_id=auth.require_business_owner.return_value, verify_owner=BusinessOwnerRepository.can_review_ticket,
        )
    else:
        approvals.record_quote_decision.side_effect = results
        recipient = TicketRecipient("customer", auth.require_customer.return_value)
        verify = call.require_customer("verified-token")
        record = call.record_quote_decision(
            ticket_id=TICKET_ID, approval_id=APPROVAL_ID, decision=decision,
            customer_id=auth.require_customer.return_value, quote_id=QUOTE_ID,
        )

    headers = {**AUTH, "X-Customer-ID": str(uuid4()), "X-Business-Owner-ID": str(uuid4())}
    for _ in range(2):
        response = client.post(path, json={"decision": decision}, headers=headers)
        assert response.status_code == 200
        assert response.json == {"approval_id": str(APPROVAL_ID), "decision": decision}
        assert response.headers["Cache-Control"] == "no-store"
        assert "Set-Cookie" not in response.headers
    assert auth.mock_calls == [verify, verify]
    assert approvals.mock_calls == [record, record]
    client.application.extensions["ticket_event_service"].sync_after_decision.assert_called_once_with(recipient)


def test_notification_failure_does_not_change_a_committed_decision(client, caplog):
    services = client.application.extensions
    services["approval_service"].record_quote_decision.return_value = ApprovalResult(
        APPROVAL_ID, "approved", new_decision=True,
    )
    services["ticket_event_service"].sync_after_decision.side_effect = RuntimeError("sensitive details")
    response = client.post(CUSTOMER, json=BODY, headers=AUTH)
    assert response.status_code == 200
    assert response.json == {"approval_id": str(APPROVAL_ID), "decision": "approved"}
    assert "Approval sync failed" in caplog.text
    assert "sensitive details" not in caplog.text + response.text


@pytest.mark.parametrize("path", [OWNER, CUSTOMER])
def test_guest_invalid_token_and_wrong_role_cannot_decide(client, path):
    auth = client.application.extensions["authentication_service"]
    assert client.post(path, json=BODY).status_code == 401
    assert client.post(path, json=BODY, headers={**AUTH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not auth.mock_calls
    verify = auth.require_business_owner if path == OWNER else auth.require_customer
    verify.side_effect = [InvalidAccessToken(), PermissionError()]
    assert client.post(path, json=BODY, headers=AUTH).status_code == 401
    assert client.post(path, json=BODY, headers=AUTH).status_code == 403
    assert not client.application.extensions["approval_service"].mock_calls


@pytest.mark.parametrize("body", [
    {}, {"decision": "pending"}, {"decision": "accepted"}, {"decision": True}, {"decision": None},
    {**BODY, "customer_id": str(uuid4())}, {**BODY, "owner_id": str(uuid4())}, {**BODY, "verify_owner": True},
    {**BODY, "quote_id": str(uuid4())}, {**BODY, "approval_id": str(uuid4())}, {**BODY, "decided_at": "now"},
])
def test_decision_is_the_only_accepted_field(client, body):
    for path in (OWNER, CUSTOMER):
        response = client.post(path, json=body, headers=AUTH)
        assert response.status_code == 400 and response.json["code"] == "bad_request"
    assert not client.application.extensions["approval_service"].mock_calls


@pytest.mark.parametrize("path", [OWNER, CUSTOMER])
def test_request_format_and_size_are_checked_before_recording(client, path):
    assert client.post(path + "?decision=declined", json=BODY, headers=AUTH).status_code == 400
    assert client.post(path, data=BODY, headers=AUTH).status_code == 415
    assert client.post(path, data="{", content_type="application/json", headers=AUTH).status_code == 400
    limit = client.application.config["APPROVAL_MAX_REQUEST_BYTES"]
    assert client.post(path, json={"decision": "x" * limit}, headers=AUTH).status_code == 413
    assert not client.application.extensions["approval_service"].mock_calls


@pytest.mark.parametrize("path", [OWNER, CUSTOMER])
@pytest.mark.parametrize("error, status, code", [
    (PermissionError, 404, "not_found"), (ApprovalNotFound, 404, "not_found"),
    (ApprovalConflict, 409, "conflict"), (SQLAlchemyError, 503, "service_unavailable"),
    (ValueError, 500, "internal_server_error"),
])
def test_failures_do_not_disclose_approval_details(client, path, error, status, code, caplog):
    approvals = client.application.extensions["approval_service"]
    record = approvals.record_owner_decision if path == OWNER else approvals.record_quote_decision
    record.side_effect = error("private approval details")
    response = client.post(path, json=BODY, headers=AUTH)
    client.application.extensions["ticket_event_service"].sync_after_decision.assert_not_called()
    assert response.status_code == status and response.json["code"] == code
    assert "private approval details" not in response.text + caplog.text


def test_missing_approval_service_returns_unavailable(client):
    del client.application.extensions["approval_service"]
    assert client.post(OWNER, json=BODY, headers=AUTH).status_code == 503
