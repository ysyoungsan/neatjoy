from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from unittest.mock import ANY, Mock, call
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed
from backend_core.repositories.customer import PropertyRegistrationConflict
from backend_core.repositories.message import MessageConflict
from backend_core.repositories.ticket import InactiveTicketType
from backend_core.schemas.conversation import (
    BookingConfirmation, BookingReceipt, BookingReview,
    ConversationHistory, ConversationSummary, ConversationTurn, JoyReply, MessageResult, PendingTurn,
    PropertyOption, PropertyOptions, PropertyRegistrationResult, PropertySelection,
)
from backend_core.schemas.property import PropertyRegistration
from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.booking_service import BookingUnavailable
from backend_core.services.conversation_service import ConversationService
from backend_core.services.guest_session_service import GuestSessionAccess, GuestSessionService
from src.agents.joy import JoyAgent
from src.app import create_app
from src.clients.supabase_auth_client import InvalidAccessToken, SupabaseAuthUnavailable
from src.services.joy_service import JoyService, JoyUnavailable


CHATS = "/conversations"
CHAT_ID = uuid4()
MESSAGES = f"{CHATS}/{CHAT_ID}/messages"
PROPERTIES = f"{CHATS}/{CHAT_ID}/properties"
SELECT_PROPERTY = f"{PROPERTIES}/select"
REVIEW = f"{CHATS}/{CHAT_ID}/booking/review"
CONFIRM = f"{CHATS}/{CHAT_ID}/booking/confirm"
CONFIRMATION = {"booking_revision": 4, "review_key": "a" * 64}
CLOSE = f"{CHATS}/{CHAT_ID}/close"
BODY = {"text": "Can I get a quote?", "client_message_key": "first"}
AUTH = {"Authorization": "Bearer customer-token"}
COOKIE = "__Host-neatjoy_guest"
ADDRESS = {"street_address": "1 Test St", "suburb": "Test", "region": "NSW", "postcode": "2000", "role": "tenant"}


@pytest.fixture
def client(monkeypatch):
    for key in (
        "DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER", "OPENAI_API_KEY", "JOY_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GUEST_SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("BOOKING_TICKET_TYPE_KEY", "cleaning_request")
    app = create_app()
    app.testing = True
    client = app.test_client()
    auth = Mock(spec=AuthenticationService)
    auth.require_customer.return_value = uuid4()
    guests = Mock(spec=GuestSessionService)
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    guest = GuestSessionAccess(uuid4(), expiry, token_urlsafe(32))
    guests.require_guest_access.return_value = guest
    client.set_cookie(COOKIE, guest.token)
    app.extensions.update(
        conversation_service=Mock(spec=ConversationService),
        joy_service=Mock(spec=JoyService),
        authentication_service=auth,
        guest_session_service=guests,
    )
    return client


@pytest.fixture
def turn():
    question = MessageResult(
        id=uuid4(), conversation_id=CHAT_ID, sequence_no=4, role="customer",
        content_json={"blocks": [{"type": "text", "text": BODY["text"]}]},
        client_message_key=BODY["client_message_key"], reply_to_message_id=uuid4(), created_at=datetime.now(UTC),
    )
    answer = MessageResult(
        id=uuid4(), conversation_id=CHAT_ID, sequence_no=5, role="assistant",
        content_json={"blocks": [{"type": "text", "text": "How many bathrooms?"}], "action": "none"},
        client_message_key=None, reply_to_message_id=question.id, created_at=datetime.now(UTC),
    )
    return ConversationTurn(customer_message=question, assistant_message=answer)


def test_customer_reviews_and_confirms_without_invoking_joy(client):
    services = client.application.extensions
    del services["joy_service"]
    customer_id = services["authentication_service"].require_customer.return_value
    chats = services["conversation_service"]
    address = {key: value for key, value in ADDRESS.items() if key != "role"}
    review = BookingReview(
        **CONFIRMATION, property=PropertyOption(customer_property_id=uuid4(), country_code="AU", **address),
        service_name="Bathroom wash", frequency_name="Once", bathroom_count=1, owner_review_required=True,
        assessment={"booking": {}, "bathrooms": [{"answers": {"screen": True}}]},
        answer_labels={"screen": "Screen"},
    )
    chats.review_booking.return_value = review
    chats.confirm_booking.return_value = BookingReceipt(ticket_id=uuid4())
    page = client.get(REVIEW, headers=AUTH)
    assert page.status_code == 200 and page.json == review.model_dump(mode="json")
    assert "access_notes" not in page.json
    result = client.post(CONFIRM, headers=AUTH, json=CONFIRMATION)
    assert result.status_code == 200 and result.json == chats.confirm_booking.return_value.model_dump(mode="json")
    assert result.headers["Cache-Control"] == page.headers["Cache-Control"] == "no-store"
    assert chats.mock_calls == [
        call.review_booking(CHAT_ID, customer_id=customer_id),
        call.confirm_booking(CHAT_ID, customer_id=customer_id, confirmation=BookingConfirmation(**CONFIRMATION),
                             ticket_type_key="cleaning_request"),
    ]


@pytest.mark.parametrize("key", ["", "bad key", "reconciliation", "a" * 101])
def test_invalid_booking_ticket_type_fails_at_startup(monkeypatch, key):
    monkeypatch.setenv("BOOKING_TICKET_TYPE_KEY", key)
    with pytest.raises(ValueError):
        create_app()


@pytest.mark.parametrize("body", [
    {}, {"booking_revision": 4}, {"review_key": "a" * 64},
    *[CONFIRMATION | {"booking_revision": value} for value in (True, -1, None, "4")],
    *[CONFIRMATION | {"review_key": value} for value in (None, 42, "x" * 64, "a" * 63)],
    *[CONFIRMATION | {key: "untrusted"} for key in (
        "ticket_type_key", "request_key", "customer_id", "customer_property_id", "configuration", "price", "draft",
    )],
])
def test_booking_confirmation_rejects_missing_or_untrusted_data(client, body):
    assert client.post(CONFIRM, headers=AUTH, json=body).status_code == 400
    client.application.extensions["conversation_service"].confirm_booking.assert_not_called()


def test_booking_endpoints_reject_unexpected_queries_and_invalid_media(client):
    assert client.get(REVIEW + "?customer_id=1", headers=AUTH).status_code == 400
    assert client.get(REVIEW, headers=AUTH, json={"draft": {}}).status_code == 400
    assert client.post(CONFIRM + "?price=1", headers=AUTH, json=CONFIRMATION).status_code == 400
    assert client.post(CONFIRM, headers=AUTH, data="untrusted").status_code == 415
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("failure,status", [
    (PermissionError, 404), (ConversationClosed, 409), (BookingRevisionConflict, 409),
    (BookingUnavailable, 503), (InactiveTicketType, 503), (SQLAlchemyError, 503),
])
def test_booking_errors_are_safe(client, caplog, failure, status):
    chats = client.application.extensions["conversation_service"]
    chats.review_booking.side_effect = chats.confirm_booking.side_effect = failure("private booking")
    for response in (client.get(REVIEW, headers=AUTH), client.post(CONFIRM, headers=AUTH, json=CONFIRMATION)):
        assert response.status_code == status
        assert "private booking" not in response.text + caplog.text


def test_customer_can_list_and_select_properties_without_joy(client):
    services = client.application.extensions
    del services["joy_service"]
    chats = services["conversation_service"]
    customer_id = services["authentication_service"].require_customer.return_value
    link = uuid4()
    option = PropertyOption(
        customer_property_id=link, street_address="1 Test St", suburb="Test", region="NSW",
        postcode="2000", country_code="AU",
    )
    options = PropertyOptions(properties=[option], selected_customer_property_id=None, booking_revision=2)
    chats.list_properties.return_value = options
    chats.select_property.return_value = PropertySelection(selected_customer_property_id=link, booking_revision=3)
    page = client.get(PROPERTIES + "?limit=5&offset=1", headers=AUTH)
    assert page.status_code == 200 and page.json == options.model_dump(mode="json")
    assert page.headers["Cache-Control"] == "no-store"
    selection = {"customer_property_id": str(link), "booking_revision": 2}
    response = client.post(SELECT_PROPERTY, json=selection, headers=AUTH)
    assert response.status_code == 200
    assert response.json == {"selected_customer_property_id": str(link), "booking_revision": 3}
    chats.list_properties.assert_called_once_with(CHAT_ID, customer_id=customer_id, limit=5, offset=1)
    chats.select_property.assert_called_once_with(
        CHAT_ID, customer_id=customer_id, customer_property_id=link, booking_revision=2,
    )
    services["guest_session_service"].require_guest_access.assert_not_called()


@pytest.mark.parametrize("already_selected", [True, False])
def test_register_property_uses_the_verified_customer_and_returns_both_links(client, already_selected):
    services = client.application.extensions
    chats = services["conversation_service"]
    customer_id = services["authentication_service"].require_customer.return_value
    link = uuid4()
    saved = PropertyRegistrationResult(
        customer_property_id=link, selected_customer_property_id=uuid4() if already_selected else link,
        booking_revision=2 if already_selected else 3,
    )
    chats.register_property.return_value = saved
    body = {"property": ADDRESS | {"street_address": "  1   Test St "}, "booking_revision": 2}
    response = client.post(PROPERTIES, headers=AUTH, json=body)
    assert response.status_code == 200 and response.json == saved.model_dump(mode="json")
    assert response.headers["Cache-Control"] == "no-store"
    chats.register_property.assert_called_once_with(
        CHAT_ID, customer_id=customer_id, details=PropertyRegistration(**ADDRESS), booking_revision=2,
    )
    services["guest_session_service"].require_guest_access.assert_not_called()
    assert not services["joy_service"].mock_calls


@pytest.mark.parametrize("changes", [
    {"street_address": ""}, {"street_address": "x" * 251}, {"street_address": "bad\x00address"},
    {"suburb": "  "}, {"region": None}, {"postcode": "123"}, {"postcode": 2000}, {"postcode": "20 0"},
    {"country_code": "US"}, {"role": ""}, {"role": "bad role"}, {"customer_id": str(uuid4())},
    {"property_id": str(uuid4())}, {"customer_property_id": str(uuid4())}, {"access_notes": "private"},
    {"timezone": "UTC"}, {"booking_revision": 3},
])
def test_registration_rejects_invalid_or_protected_property_fields(client, changes):
    body = {"property": ADDRESS | changes, "booking_revision": 0}
    response = client.post(PROPERTIES, headers=AUTH, json=body)
    assert response.status_code == 400 and response.json["code"] == "bad_request"
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("body", [
    {}, {"property": ADDRESS}, {"booking_revision": 1}, {"property": ADDRESS, "booking_revision": False},
    {"property": ADDRESS, "booking_revision": -1}, {"property": ADDRESS, "booking_revision": "1"},
    {"property": ADDRESS, "booking_revision": 0, "customer_id": str(uuid4())},
    {"property": ADDRESS, "booking_revision": 0, "select": True},
])
def test_registration_requires_just_a_property_and_revision(client, body):
    assert client.post(PROPERTIES, headers=AUTH, json=body).status_code == 400
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("failure,status", [
    (PermissionError, 404), (ConversationClosed, 409), (BookingRevisionConflict, 409),
    (PropertyRegistrationConflict, 409), (SQLAlchemyError, 503),
])
def test_registration_failures_are_safe(client, caplog, failure, status):
    chats = client.application.extensions["conversation_service"]
    chats.register_property.side_effect = failure("private address")
    response = client.post(PROPERTIES, headers=AUTH, json={"property": ADDRESS, "booking_revision": 0})
    assert response.status_code == status and "private address" not in response.text + caplog.text


@pytest.mark.parametrize("path,method", [
    (PROPERTIES, "GET"), (PROPERTIES, "POST"), (SELECT_PROPERTY, "POST"), (REVIEW, "GET"), (CONFIRM, "POST"),
])
def test_guest_cookies_cannot_access_customer_booking_endpoints(client, path, method):
    assert client.open(path, method=method).status_code == 401
    assert client.open(path, method=method, headers=AUTH | {"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("changes", [
    {"booking_revision": None}, {"booking_revision": True}, {"booking_revision": -1}, {"booking_revision": "0"},
    {"customer_property_id": None}, {"customer_property_id": "bad"}, {"customer_id": str(uuid4())},
    {"property_id": str(uuid4())}, {"booking_draft": {}},
])
def test_property_selection_requires_a_revision_and_link_only(client, changes):
    body = {"customer_property_id": str(uuid4()), "booking_revision": 0}
    response = client.post(SELECT_PROPERTY, headers=AUTH, json=body | changes)
    assert response.status_code == 400
    assert not client.application.extensions["conversation_service"].mock_calls


def test_property_requests_reject_invalid_bodies_and_queries(client):
    assert client.get(PROPERTIES + "?customer_id=1", headers=AUTH).status_code == 400
    assert client.get(PROPERTIES + "?limit=0", headers=AUTH).status_code == 400
    assert client.post(PROPERTIES, headers=AUTH, data="bad").status_code == 415
    assert client.post(PROPERTIES + "?select=true", headers=AUTH, json={}).status_code == 400
    assert client.post(SELECT_PROPERTY, headers=AUTH, data="bad").status_code == 415
    assert client.post(SELECT_PROPERTY, headers=AUTH, json={}).status_code == 400
    assert client.post(SELECT_PROPERTY + "?booking_revision=1", headers=AUTH, json={}).status_code == 400
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("failure,status", [
    (PermissionError, 404), (ConversationClosed, 409), (BookingRevisionConflict, 409),
])
def test_property_selection_errors_are_safe(client, failure, status):
    chats = client.application.extensions["conversation_service"]
    chats.select_property.side_effect = failure("private address")
    body = {"customer_property_id": str(uuid4()), "booking_revision": 1}
    response = client.post(SELECT_PROPERTY, headers=AUTH, json=body)
    assert response.status_code == status and "private address" not in response.text


@pytest.mark.parametrize("signed_in", [False, True])
def test_conversation_lifecycle_uses_one_verified_owner_per_request(client, signed_in, turn):
    services = client.application.extensions
    auth = services["authentication_service"]
    guests = services["guest_session_service"]
    guest = guests.require_guest_access.return_value
    chats = services["conversation_service"]
    joy = services["joy_service"]
    customer_id = auth.require_customer.return_value
    owner = {"customer_id": customer_id} if signed_in else {"guest_session_id": guest.guest_session_id}
    headers = AUTH if signed_in else {}
    chat = ConversationSummary(id=CHAT_ID, status="open", created_at=turn.customer_message.created_at)
    reply_id = turn.customer_message.reply_to_message_id
    history = ConversationHistory(conversation=chat, messages=[turn.customer_message, turn.assistant_message])
    closed = chat.model_copy(update={"status": "closed"})
    chats.create_conversation.return_value = chat
    chats.list_conversations.return_value = [chat]
    joy.submit_message.return_value = turn
    chats.get_history.return_value = history
    chats.close_conversation.return_value = closed

    created = client.post(CHATS, headers=headers)
    listing = client.get(CHATS + "?limit=5&offset=2", headers=headers)
    submitted = client.post(MESSAGES, json={**BODY, "reply_to_message_id": str(reply_id)}, headers=headers)
    page = client.get(MESSAGES + "?after_sequence=3&limit=4", headers=headers)
    ended = client.post(CLOSE, json={}, headers=headers)
    assert created.json == chat.model_dump(mode="json")
    assert listing.json == {"conversations": [created.json]}
    assert submitted.json == turn.model_dump(mode="json")
    assert submitted.json["assistant_message"]["reply_to_message_id"] == submitted.json["customer_message"]["id"]
    joy.submit_message.assert_called_once_with(CHAT_ID, **BODY, reply_to_message_id=reply_id, **owner)
    assert page.json == history.model_dump(mode="json")
    assert ended.json == closed.model_dump(mode="json")
    assert chats.mock_calls == [
        call.create_conversation(**owner),
        call.list_conversations(limit=5, offset=2, **owner),
        call.get_history(CHAT_ID, after_sequence=3, limit=4, **owner),
        call.close_conversation(CHAT_ID, **owner),
    ]
    for response in (created, listing, submitted, page, ended):
        assert response.status_code == (201 if response is created else 200)
        assert response.headers["Cache-Control"] == "no-store"
        assert str(customer_id) not in response.text and str(guest.guest_session_id) not in response.text
        assert guest.token not in response.text
        if signed_in:
            assert "Set-Cookie" not in response.headers
        else:
            assert "HttpOnly" in response.headers["Set-Cookie"]
    if signed_in:
        assert auth.mock_calls == [call.require_customer("customer-token")] * 5
        assert not guests.mock_calls
    else:
        assert guests.mock_calls == [call.require_guest_access(guest.token)] * 5
        assert not auth.mock_calls
        assert client.get_cookie(COOKIE).expires == guest.expires_at


@pytest.mark.parametrize("header", ["", "Basic token", "Bearer", "Bearer two tokens"])
def test_malformed_authorization_never_falls_back_to_guest(client, header):
    response = client.get(CHATS, headers={"Authorization": header})
    assert response.status_code == 401
    assert all(not service.mock_calls for service in client.application.extensions.values())


@pytest.mark.parametrize("error, status", [
    (InvalidAccessToken, 401), (PermissionError, 403), (SupabaseAuthUnavailable, 503),
])
@pytest.mark.parametrize("path", [CHATS, MESSAGES])
def test_rejected_customer_never_falls_back_or_creates_a_profile(client, error, status, path, caplog):
    services = client.application.extensions
    auth = services["authentication_service"]
    auth.require_customer.side_effect = error("private authentication details")
    response = client.post(path, headers=AUTH, json=BODY if path == MESSAGES else None)
    assert response.status_code == status and "Set-Cookie" not in response.headers
    assert "private authentication details" not in caplog.text + response.text
    assert auth.mock_calls == [call.require_customer("customer-token")]
    assert not services["guest_session_service"].mock_calls
    assert not services["conversation_service"].mock_calls
    services["joy_service"].submit_message.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_expired_guest_cannot_start_a_replacement_session(client, missing):
    services = client.application.extensions
    guests = services["guest_session_service"]
    if missing:
        client.delete_cookie(COOKIE)
    guests.require_guest_access.side_effect = PermissionError
    response = client.get(MESSAGES)
    assert response.status_code == 401 and "Set-Cookie" not in response.headers
    token = None if missing else guests.require_guest_access.return_value.token
    guests.require_guest_access.assert_called_once_with(token)
    guests.start_session.assert_not_called()
    assert not services["conversation_service"].mock_calls


@pytest.mark.parametrize("path, method", [(MESSAGES, "GET"), (MESSAGES, "POST"), (CLOSE, "POST")])
def test_missing_and_foreign_conversations_are_indistinguishable(client, path, method):
    chats = client.application.extensions["conversation_service"]
    joy = client.application.extensions["joy_service"]
    for operation in (chats.get_history, joy.submit_message, chats.close_conversation):
        operation.side_effect = PermissionError
    response = client.open(path, method=method, json=BODY if method == "POST" and path == MESSAGES else None)
    assert response.status_code == 404 and response.json == {"code": "not_found", "error": "Not Found"}
    assert response.headers["Cache-Control"] == "no-store"
    assert "Set-Cookie" not in response.headers


def test_guest_can_retry_generation_and_replay_the_saved_pair(client, turn, caplog):
    services = client.application.extensions
    chats = services["conversation_service"]
    agent = Mock(spec=JoyAgent, history_limit=10)
    services["joy_service"] = JoyService(chats, agent)
    turn.customer_message.reply_to_message_id = None
    reply = JoyReply(text="Please verify your email.", action="request_sign_in")
    turn.assistant_message.content_json = {"blocks": [{"type": "text", "text": reply.text}], "action": reply.action}
    pending = PendingTurn(history=[turn.customer_message])
    chats.start_turn.side_effect = [pending, pending, turn]
    chats.save_assistant_reply.return_value = turn
    agent.reply.side_effect = [TimeoutError("private provider details"), reply]

    failed = client.post(MESSAGES, json=BODY)
    assert failed.status_code == 503
    assert failed.json == {"code": "service_unavailable", "error": "Service Unavailable"}
    assert "private provider details" not in caplog.text + failed.text
    assert "Set-Cookie" not in failed.headers
    chats.save_assistant_reply.assert_not_called()

    retry = client.post(MESSAGES, json=BODY)
    replay = client.post(MESSAGES, json=BODY)
    assert retry.status_code == replay.status_code == 200
    assert retry.json == replay.json == turn.model_dump(mode="json")
    assert retry.json["assistant_message"]["content_json"]["action"] == "request_sign_in"
    assert agent.reply.await_args_list == [call(pending, is_guest=True, booking=ANY)] * 2
    assert agent.reply.await_args_list[0].kwargs["booking"] is not agent.reply.await_args_list[1].kwargs["booking"]
    chats.save_assistant_reply.assert_called_once()


@pytest.mark.parametrize("failure", [MessageConflict, BookingRevisionConflict])
def test_message_conflict_is_safe(client, caplog, failure):
    joy = client.application.extensions["joy_service"]
    joy.submit_message.side_effect = failure("private details")
    conflict = client.post(MESSAGES, json={**BODY, "text": "Different message"})
    assert conflict.status_code == 409 and conflict.json == {"code": "conflict", "error": "Conflict"}
    assert "private details" not in conflict.text + caplog.text


def test_missing_joy_blocks_submission_but_keeps_history_available(client, turn):
    services = client.application.extensions
    del services["joy_service"]
    chats = services["conversation_service"]
    unavailable = client.post(MESSAGES, json=BODY)
    assert unavailable.status_code == 503 and unavailable.json["code"] == "service_unavailable"
    assert not chats.mock_calls
    chats.get_history.return_value = ConversationHistory(
        conversation=ConversationSummary(id=CHAT_ID, status="open", created_at=turn.customer_message.created_at),
        messages=[turn.customer_message, turn.assistant_message],
    )
    assert client.get(MESSAGES).json == chats.get_history.return_value.model_dump(mode="json")


@pytest.mark.parametrize("failure", [JoyUnavailable, SQLAlchemyError])
def test_message_failure_does_not_leak_details_or_return_a_partial_turn(client, caplog, failure):
    client.application.extensions["joy_service"].submit_message.side_effect = failure("private details")
    response = client.post(MESSAGES, json=BODY, headers=AUTH)
    assert response.status_code == 503
    assert response.json == {"code": "service_unavailable", "error": "Service Unavailable"}
    assert response.headers["Cache-Control"] == "no-store"
    assert "private details" not in response.text + caplog.text


def test_incomplete_turn_is_never_a_successful_response(client, turn, caplog):
    client.application.extensions["joy_service"].submit_message.return_value = turn.customer_message
    response = client.post(MESSAGES, json=BODY)
    assert response.status_code == 500 and response.json["code"] == "internal_server_error"
    assert BODY["text"] not in response.text + caplog.text


@pytest.mark.parametrize("changes", [
    {"text": None}, {"text": "  "}, {"text": 1}, {"text": "bad\x00text"},
    {"client_message_key": ""}, {"client_message_key": "x" * 151}, {"client_message_key": None},
    {"role": "assistant"}, {"customer_id": str(uuid4())}, {"guest_session_id": str(uuid4())},
    {"reply_to_message_id": "not-a-uuid"}, {"content_json": {}}, {"action": "request_sign_in"}, {"is_guest": True},
    {"booking_draft": {}}, {"booking_update": {}}, {"booking_revision": 0},
    {"selected_customer_property_id": str(uuid4())}, {"customer_property_id": str(uuid4())},
])
def test_bad_messages_and_caller_supplied_identity_are_rejected(client, changes):
    response = client.post(MESSAGES, json={**BODY, **changes})
    assert response.status_code == 400 and response.json == {"code": "bad_request", "error": "Bad Request"}
    assert not client.application.extensions["conversation_service"].mock_calls
    client.application.extensions["joy_service"].submit_message.assert_not_called()


def test_message_requires_bounded_json_with_a_key(client):
    unsupported = client.post(MESSAGES, data="private")
    assert unsupported.status_code == 415 and unsupported.json["code"] == "unsupported_media_type"
    assert client.post(MESSAGES, data="{", content_type="application/json").status_code == 400
    assert client.post(MESSAGES, json={"text": "private"}).status_code == 400
    client.application.config["CONVERSATION_MAX_REQUEST_BYTES"] = 100
    oversized = client.post(MESSAGES, json={**BODY, "text": "x" * 101})
    assert oversized.status_code == 413 and oversized.json["code"] == "payload_too_large"
    assert not client.application.extensions["conversation_service"].mock_calls
    client.application.extensions["joy_service"].submit_message.assert_not_called()


def test_unexpected_message_error_is_not_a_conflict(client, caplog):
    joy = client.application.extensions["joy_service"]
    joy.submit_message.side_effect = ValueError("private message details")
    response = client.post(MESSAGES, json=BODY)
    assert response.status_code == 500
    assert response.json == {"code": "internal_server_error", "error": "Internal Server Error"}
    assert "private message details" not in response.text + caplog.text
    assert "Set-Cookie" not in response.headers


def test_invalid_service_output_is_not_a_client_error(client, caplog):
    chats = client.application.extensions["conversation_service"]
    chats.list_conversations.return_value = [{"id": "private invalid result"}]
    response = client.get(CHATS)
    assert response.status_code == 500 and response.json["code"] == "internal_server_error"
    assert "private invalid result" not in response.text + caplog.text


@pytest.mark.parametrize("path", [CHATS, MESSAGES, CLOSE])
def test_writes_reject_owner_fields_and_cross_site_requests(client, path):
    assert client.post(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post(path, json={"customer_id": str(uuid4())}).status_code == 400
    assert client.post(path + "?guest_session_id=1").status_code == 400
    assert not client.application.extensions["conversation_service"].mock_calls
    client.application.extensions["joy_service"].submit_message.assert_not_called()


@pytest.mark.parametrize("path", [
    CHATS + "?limit=0", CHATS + "?limit=101", CHATS + "?offset=-1", CHATS + "?limit=1&limit=2",
    CHATS + "?customer_id=1", MESSAGES + "?after_sequence=1.0", MESSAGES + "?after_sequence=2147483648",
    MESSAGES + "?offset=2", MESSAGES + "?limit=abc",
])
def test_invalid_pagination_is_rejected(client, path):
    assert client.get(path).status_code == 400
    assert not client.application.extensions["conversation_service"].mock_calls


@pytest.mark.parametrize("missing, headers", [
    ("conversation_service", {}), ("authentication_service", AUTH), ("guest_session_service", {}),
])
def test_unconfigured_service_fails_closed(client, missing, headers):
    del client.application.extensions[missing]
    assert client.get(CHATS, headers=headers).status_code == 503


def test_database_failure_does_not_expose_private_details(client, caplog):
    chats = client.application.extensions["conversation_service"]
    chats.list_conversations.side_effect = SQLAlchemyError("private database details")
    response = client.get(CHATS)
    assert response.status_code == 503 and "Set-Cookie" not in response.headers
    assert "private database details" not in response.text + caplog.text
