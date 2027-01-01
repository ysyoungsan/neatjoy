from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.schemas.approval import QuoteHistory
from backend_core.schemas.conversation import PropertyOption
from backend_core.schemas.ticket import CustomerTicketStatus
from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.booking_history_service import BookingHistoryService
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken


TICKET_ID = uuid4()
STATUS = f"/tickets/{TICKET_ID}/status"
HISTORY = "/quotes/history"
AUTH = {"Authorization": "Bearer verified-token"}


@pytest.fixture
def client(monkeypatch):
    for key in ("DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER"):
        monkeypatch.delenv(key, raising=False)
    app = create_app()
    app.testing = True
    auth = Mock(spec=AuthenticationService)
    auth.require_customer.return_value = uuid4()
    app.extensions.update(authentication_service=auth, booking_history_service=Mock(spec=BookingHistoryService))
    return app.test_client()


def test_customer_views_ticket_and_filtered_history(client):
    auth = client.application.extensions["authentication_service"]
    service = client.application.extensions["booking_history_service"]
    customer_id = auth.require_customer.return_value
    now = datetime.now(timezone.utc)
    service.ticket_status.return_value = CustomerTicketStatus(
        ticket_id=TICKET_ID, status="closed", closure_reason="declined", submitted_at=now, updated_at=now,
        property=PropertyOption(customer_property_id=uuid4(), street_address="1 Test St",
                                suburb="Test", region="NSW", postcode="2000", country_code="AU"),
    )
    service.quote_history.return_value = QuoteHistory(quotes=[], next_offset=None)
    headers = {**AUTH, "X-Customer-ID": str(uuid4())}
    status = client.get(STATUS, headers=headers)
    assert status.status_code == 200 and status.json == service.ticket_status.return_value.model_dump(mode="json")
    service.ticket_status.assert_called_once_with(TICKET_ID, customer_id=customer_id)
    page = dict(ticket_id=TICKET_ID, limit=3, offset=6)
    history = client.get(HISTORY, headers=headers, query_string=page)
    assert history.status_code == 200 and history.json == {"quotes": [], "next_offset": None}
    service.quote_history.assert_called_once_with(customer_id=customer_id, **page)
    for response in (status, history):
        assert response.headers["Cache-Control"] == "no-store" and "Set-Cookie" not in response.headers


@pytest.mark.parametrize("path", [STATUS, HISTORY])
def test_only_verified_customers_can_read_history(client, path):
    auth = client.application.extensions["authentication_service"]
    assert client.get(path).status_code == 401
    assert client.get(path, headers={**AUTH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    auth.require_customer.side_effect = [InvalidAccessToken(), PermissionError()]
    assert client.get(path, headers=AUTH).status_code == 401
    assert client.get(path, headers=AUTH).status_code == 403
    assert not client.application.extensions["booking_history_service"].mock_calls


@pytest.mark.parametrize("path", [
    STATUS + "?limit=1", STATUS + "?customer_id=other", HISTORY + "?ticket_id=invalid",
    HISTORY + "?limit=0", HISTORY + "?limit=101", HISTORY + "?offset=-1", HISTORY + "?offset=1&offset=2",
    HISTORY + "?status=draft", HISTORY + f"?customer_id={uuid4()}",
])
def test_rejects_invalid_query_before_reading(client, path):
    assert client.get(path, headers=AUTH).status_code == 400
    assert not client.application.extensions["booking_history_service"].mock_calls


@pytest.mark.parametrize("path", [STATUS, HISTORY])
def test_get_rejects_bodies_and_handles_unavailable_dependencies(client, path, caplog):
    service = client.application.extensions["booking_history_service"]
    assert client.get(path, headers=AUTH, json={}).status_code == 400
    assert not service.mock_calls
    read = service.ticket_status if path == STATUS else service.quote_history
    read.side_effect = SQLAlchemyError("private booking details")
    response = client.get(path, headers=AUTH)
    assert response.status_code == 503 and "private booking details" not in response.text + caplog.text
    del client.application.extensions["booking_history_service"]
    assert client.get(path, headers=AUTH).status_code == 503


def test_unknown_or_inaccessible_ticket_does_not_reveal_ownership(client):
    service = client.application.extensions["booking_history_service"]
    service.ticket_status.side_effect = PermissionError("private booking details")
    response = client.get(STATUS, headers=AUTH)
    assert response.status_code == 404 and response.json == {"code": "not_found", "error": "Not Found"}
