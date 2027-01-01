"""Joy's tool boundary using synthetic published rules and a simulated model."""

import json
from datetime import UTC, datetime
from functools import partial
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from openai.types.responses import Response, ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText
from pydantic import ValidationError

from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed
from backend_core.schemas.approval import QuoteHistory, QuoteHistoryItem
from backend_core.schemas.booking import BookingDraft
from backend_core.schemas.booking_rules import BookingConfiguration, BookingRules
from backend_core.schemas.conversation import JoyReply, MessageResult, PendingTurn, PropertyOption
from backend_core.schemas.ticket import CustomerTicketStatus
from backend_core.services.booking_draft_service import BookingContext
from backend_core.services.booking_history_service import BookingHistoryService
from backend_core.services.conversation_service import ConversationService
from src.agents.joy import JoyAgent
from src.agents.tools.booking import BookingEdit, BookingHistoryTools, BookingTools
from src.clients.joy_client import JoyClient
from src.config import JoyConfig
from src.services.joy_service import JoyService, JoyUnavailable


@pytest.fixture
def context():
    rules = BookingRules.model_validate({
        "service_rules": {
            "schema_version": 2, "service_area": {"country_code": "AU", "postcodes": ["2000"]},
            "frequencies": [
                {"key": "visit", "name": "Single visit", "type": "once"},
                {"key": "unused", "name": "Weekly", "type": "recurring", "interval_weeks": 1},
            ],
            "services": [{
                "key": "wash", "name": "Bathroom wash", "description": "Synthetic service",
                "inclusions": ["Mirror"], "exclusions": ["Repairs"], "frequencies": ["visit"],
                "assessment_profile": "rooms", "pricing_plan": "internal_rates",
                "eligibility": {"owner_review_required": False, "max_bathrooms_for_auto_quote": 1},
            }],
        },
        "assessment_rules": {
            "schema_version": 1, "profiles": [{"key": "rooms", "factors": ["screen", "condition"]}],
            "factors": [
                {"key": "screen", "scope": "bathroom", "type": "boolean", "required": True,
                 "label": "Screen", "question": "Is there a screen?"},
                {"key": "condition", "scope": "bathroom", "type": "choice", "required": True,
                 "label": "Condition", "question": "How is the screen?", "options": ["clear", "unsure"],
                 "when": {"factor": "screen", "operator": "equals", "value": True}, "review_on": ["unsure"]},
            ],
        },
        "pricing_rules": {
            "schema_version": 2, "currency": "AUD",
            "plans": [{"key": "internal_rates", "method": "fixed_rate",
                       "rates": [{"bathroom_count": 1, "total_minor": 9876}]}],
        },
    })
    return BookingContext(BookingConfiguration(rules, {key: uuid4() for key in BookingRules.model_fields}), None)


@pytest.fixture
def turn():
    message = MessageResult(
        id=uuid4(), conversation_id=uuid4(), sequence_no=1, role="customer",
        content_json={"blocks": [{"type": "text", "text": "One wash, no screen, postcode 2000. How much?"}]},
        client_message_key="price", reply_to_message_id=None, created_at=datetime.now(UTC),
    )
    return PendingTurn(history=[message], booking_revision=3, booking_draft=BookingDraft(access_notes="Private gate"))


def _edit(key, value, index=None):
    return BookingEdit(
        operation="set", scope="bathroom" if index is not None else "draft",
        key=key, value=value, bathroom_index=index,
    )


def _details(screen=False):
    return [_edit("service", "wash"), _edit("frequency", "visit"), _edit("screen", screen, 0)]


def test_catalogue_and_conditional_questions_use_one_private_snapshot(turn, context):
    load = Mock(return_value=context)
    tools = BookingTools(turn, load)
    load.assert_not_called()
    catalogue = tools.list_services()
    assert catalogue["services"][0]["inclusions"] == ["Mirror"]
    assert [item["key"] for item in catalogue["frequencies"]] == ["visit"]
    assert tools.estimate_price("2000") == {"status": "incomplete"}
    progress = tools.update_booking_draft(_details(screen=True))
    assert progress["has_access_notes"] and not progress["draft_complete"]
    question, = progress["questions"]
    assert question["factor"] == "condition" and question["bathroom_index"] == 0
    assert question["options"] == ["clear", "unsure"]
    assert tools.get_booking_progress() == progress
    assert tools.update_booking_draft([_edit("condition", "clear", 0)])["draft_complete"]
    assert tools.estimate_price("2000") == {"status": "estimate", "currency": "AUD", "amount": "98.76"}
    assert turn.booking_update.booking_revision == 3 and len(turn.booking_update.changes) == 4
    assert turn.booking_draft.model_dump() == {"access_notes": "Private gate"}
    output = json.dumps([catalogue, progress])
    for private in ("Private gate", "review_on", "internal_rates", "booking_revision", "eligibility", "9876"):
        assert private not in output
    load.assert_called_once_with()


@pytest.mark.parametrize("bad", [
    _edit("price", 42), _edit("customer_id", "fake"), _edit("selected_customer_property_id", "fake"),
    _edit("bathroom_count", True), _edit("service", "unknown"), _edit("condition", "clear", 0),
    _edit("screen", False, 4), _edit("frequency", "unpublished"),
])
def test_bad_batch_never_stages_partial_edits(turn, context, bad):
    tools = BookingTools(turn, lambda: context)
    result = tools.update_booking_draft([_edit("preferred_time", "morning"), bad])
    assert result == {"status": "invalid_changes"} and turn.booking_update is None
    assert tools.get_booking_progress()["draft"] == {}
    with pytest.raises(ValidationError):
        BookingEdit.model_validate(bad.model_dump() | {"customer_id": str(uuid4())})


def test_unpublished_rules_do_not_allow_updates_or_estimates(turn):
    load = Mock(side_effect=LookupError("private configuration details"))
    tools = BookingTools(turn, load)
    assert tools.list_services() == tools.get_booking_progress() == {"status": "unavailable"}
    assert tools.update_booking_draft(_details()) == tools.estimate_price("2000") == {"status": "unavailable"}
    assert turn.booking_update is None
    load.assert_called_once_with()


def test_invalid_correction_keeps_earlier_edits_but_withholds_the_price(turn, context):
    tools = BookingTools(turn, lambda: context)
    assert tools.update_booking_draft(_details())["draft_complete"]
    staged = turn.booking_update
    assert tools.update_booking_draft([_edit("bathroom_count", -1)]) == {"status": "invalid_changes"}
    assert turn.booking_update is staged
    assert tools.estimate_price("2000") == {"status": "needs_correction"}
    assert tools.update_booking_draft([_edit("bathroom_count", 2)])["missing_bathrooms"] == 1
    assert tools.estimate_price("2000") == {"status": "incomplete"}


def test_whole_room_edits_and_clear_use_the_shared_draft_contract(turn, context):
    tools = BookingTools(turn, lambda: context)
    add = BookingEdit(operation="set", scope="bathroom", key=None, bathroom_index=0, value="Ensuite")
    clear = BookingEdit(operation="clear", scope="draft", key="access_notes", bathroom_index=None, value=None)
    progress = tools.update_booking_draft([_edit("service", "wash"), add, clear])
    assert not progress["has_access_notes"] and progress["questions"][0]["factor"] == "screen"
    assert turn.booking_update.changes[1].value.label == "Ensuite"
    assert "Ensuite" not in json.dumps(progress)
    assert tools.update_booking_draft([]) == {"status": "invalid_changes"}


@pytest.mark.parametrize("existing_room", [False, True])
def test_customer_can_complete_a_new_or_partial_bathroom_in_one_turn(turn, context, existing_room):
    selected = BookingContext(context.configuration, ("AU", "2000"))
    tools = BookingTools(turn, lambda: selected)
    service, frequency, screen = _details(screen=True)
    if existing_room:
        turn.booking_draft = BookingDraft.model_validate({
            "service": "wash", "frequency": "visit", "preferred_time": "morning", "access_notes": "Private gate",
            "assessment": {"bathrooms": [{"label": "Ensuite", "answers": {}}]},
        })
    else:
        tools.update_booking_draft([
            service, frequency, _edit(None, "Ensuite", 0), _edit("preferred_time", "morning"),
        ])

    progress = tools.update_booking_draft([_edit("bathroom_count", 1), screen])
    assert [question["factor"] for question in progress["questions"]] == ["condition"]
    progress = tools.update_booking_draft([_edit("condition", "clear", 0)])
    assert progress["ready_for_confirmation"] and not progress["questions"]
    assert tools.estimate_price(None) == {"status": "estimate", "currency": "AUD", "amount": "98.76"}

    update = turn.booking_update
    assert update.booking_revision == turn.booking_revision
    draft = selected.evaluate(turn.booking_draft, update.booking_revision, update.changes).draft
    assert draft.bathroom_count == 1 and draft.preferred_time == "morning"
    assert draft.access_notes == "Private gate"
    bathroom, = draft.assessment.bathrooms
    assert bathroom.label == "Ensuite"
    assert bathroom.answers == {"screen": True, "condition": "clear"}


def test_conflicting_room_answer_does_not_overwrite_earlier_edits(turn, context):
    tools = BookingTools(turn, lambda: context)
    tools.update_booking_draft([_edit("service", "wash"), _edit(None, "Main", 0)])
    tools.update_booking_draft([_edit("screen", True, 0)])
    staged = turn.booking_update
    assert tools.update_booking_draft([_edit("screen", False, 0)]) == {"status": "invalid_changes"}
    assert turn.booking_update is staged
    assert tools.estimate_price("2000") == {"status": "needs_correction"}
    progress = tools.update_booking_draft([_edit("condition", "clear", 0)])
    assert progress["assessment_complete"]


def test_estimate_requires_a_visitor_supplied_postcode(turn, context):
    turn.history.insert(0, turn.customer_message.model_copy(update={
        "role": "assistant", "content_json": {"blocks": [{"type": "text", "text": "Is it 2001?"}]},
    }))
    tools = BookingTools(turn, lambda: context)
    tools.update_booking_draft(_details())
    assert tools.estimate_price(None) == tools.estimate_price("2001") == {"status": "postcode_required"}
    turn.customer_message.content_json["blocks"][0]["text"] = "My postcode is 2001."
    assert tools.estimate_price("2001") == {"status": "unsupported_service"}


def test_over_the_automatic_limit_requires_review_before_pricing(turn, context):
    tools = BookingTools(turn, lambda: context)
    progress = tools.update_booking_draft(_details() + [_edit("screen", False, 1)])
    assert progress["draft_complete"]
    assert tools.estimate_price("2000") == {"status": "owner_review_required"}


@pytest.mark.parametrize("postcode,expected", [("2001", "unsupported_service"), ("2000", "estimate")])
def test_selected_property_takes_precedence_over_model_postcode(turn, context, postcode, expected):
    tools = BookingTools(turn, lambda: BookingContext(context.configuration, ("AU", postcode)))
    tools.update_booking_draft(_details())
    assert tools.estimate_price("2000")["status"] == expected


def test_no_estimate_for_review_even_when_there_is_an_exact_rate(turn, context):
    tools = BookingTools(turn, lambda: context)
    result = tools.update_booking_draft(_details(screen=True) + [_edit("condition", "unsure", 0)])
    assert result["draft_complete"]
    with patch("src.agents.tools.booking.PricingService") as pricing:
        assert tools.estimate_price("2000") == {"status": "owner_review_required"}
        pricing.assert_not_called()


def _call(name, **arguments):
    call_id = uuid4().hex
    tool = ResponseFunctionToolCall(
        type="function_call", name=name, arguments=json.dumps(arguments), call_id=f"call_{call_id}",
    )
    return Response.model_construct(id=f"resp_{call_id}", status="completed", output=[tool])


def _answer(text="The indicative estimate is AUD 98.76.", action="none"):
    reply = JoyReply(text=text, action=action)
    message = ResponseOutputMessage(
        id="msg_test", type="message", role="assistant", status="completed",
        content=[ResponseOutputText(type="output_text", text=reply.model_dump_json(), annotations=[])],
    )
    return Response.model_construct(id="resp_answer", status="completed", output=[message])


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("JOY_MODEL", "test-model")
    monkeypatch.delenv("JOY_MAX_TURNS", raising=False)
    monkeypatch.setenv("JOY_TRACING_DISABLED", "true")
    return JoyAgent(JoyClient(JoyConfig.from_env()))


@pytest.fixture
def history():
    return Mock(spec=BookingHistoryService)


@pytest.fixture
def history_tools(history):
    return partial(BookingHistoryTools, service=history, ticket_type_key="request_clean", page_size=2)


@pytest.mark.parametrize("failure", [BookingRevisionConflict, ConversationClosed, PermissionError])
def test_conflict_or_lost_access_during_tool_call_leaves_the_message_pending(turn, agent, failure):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    chats.get_booking_context.side_effect = failure("Booking changed")
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(return_value=_call("get_booking_progress"))
        with pytest.raises(failure):
            JoyService(chats, agent).submit_message(
                turn.customer_message.conversation_id, text="How much?", client_message_key="price", customer_id=uuid4(),
            )
    chats.save_assistant_reply.assert_not_called()


@pytest.mark.parametrize("guest", [True, False])
def test_real_sdk_runs_booking_tools_with_only_server_bound_identity(turn, context, agent, guest, history_tools, history):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    chats.get_booking_context.return_value = context
    owner = {"customer_id": None if guest else uuid4(), "guest_session_id": uuid4() if guest else None}
    chat = turn.customer_message.conversation_id
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(side_effect=[
            _call("list_services"), _call("get_booking_progress"),
            _call("update_booking_draft", changes=[edit.model_dump() for edit in _details()]),
            _call("estimate_price", postcode="2000"), _answer(),
        ])
        joy = JoyService(chats, agent, history_tools=history_tools)
        joy.submit_message(chat, text="How much?", client_message_key="price", **owner)
    chats.get_booking_context.assert_called_once_with(chat, booking_revision=3, **owner)
    saved = chats.save_assistant_reply.call_args.kwargs
    assert saved["expected_booking_revision"] == saved["booking_update"].booking_revision == 3
    assert len(saved["booking_update"].changes) == 3
    calls = api.responses.create.await_args_list
    assert len(calls) == 5 and calls[0].kwargs["parallel_tool_calls"] is False
    tools = {tool["name"]: tool["parameters"]["properties"] for tool in calls[0].kwargs["tools"]}
    expected = {"list_services", "get_booking_progress", "update_booking_draft", "estimate_price"}
    if not guest:
        expected.update({"get_booking_status", "get_quote_history"})
        assert set(tools["get_booking_status"]) == {"this_conversation_only", "offset"}
        assert set(tools["get_quote_history"]) == {"booking_number", "offset"}
    assert set(tools) == expected
    assert not history.mock_calls
    payload = str(calls[-1].kwargs["input"])
    assert "98.76" in payload and "Private gate" not in payload
    assert str(chat) not in payload and str(owner["customer_id"] or owner["guest_session_id"]) not in payload


def test_guest_estimate_with_conditional_answers_fits_default_turn_limit(turn, context, agent):
    text = "One wash, with a clear screen, postcode 2000. How much?"
    turn.customer_message.content_json["blocks"][0]["text"] = text
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    chats.get_booking_context.return_value = context
    service, frequency, screen = _details(screen=True)
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(side_effect=[
            _call("list_services"),
            _call("get_booking_progress"),
            _call("update_booking_draft", changes=[service.model_dump(), frequency.model_dump()]),
            _call("update_booking_draft", changes=[screen.model_dump()]),
            _call("update_booking_draft", changes=[_edit("condition", "clear", 0).model_dump()]),
            _call("estimate_price", postcode="2000"),
            _answer(),
        ])
        JoyService(chats, agent).submit_message(
            turn.customer_message.conversation_id, text=text, client_message_key="price", guest_session_id=uuid4(),
        )
    assert "98.76" in str(api.responses.create.await_args.kwargs["input"])
    chats.save_assistant_reply.assert_called_once()
    saved = chats.save_assistant_reply.call_args.kwargs
    assert saved["reply"].action == "none"
    assert len(saved["booking_update"].changes) == 4


def test_customer_enquiry_uses_saved_quote_and_only_public_details(turn, agent, history_tools, history):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    customer, chat, ticket = uuid4(), turn.customer_message.conversation_id, uuid4()
    address = PropertyOption(
        customer_property_id=uuid4(), street_address="12 Private Lane", suburb="Hills",
        region="NSW", postcode="2000", country_code="AU",
    )
    now = datetime.now(UTC)
    status = CustomerTicketStatus(
        ticket_id=ticket, property=address, submitted_at=now, updated_at=now,
        status="closed", closure_reason="completed",
    )
    quote = QuoteHistoryItem(
        ticket_id=ticket, quote_id=uuid4(), revision=2, property=address, created_at=now,
        status="accepted", decision="approved", decided_at=now, expires_at=None, total_minor=12005,
        currency="AUD", terms={"note": "private terms"}, scope={"service": "wash", "access_notes": "gate code"},
    )
    history.booking_statuses.return_value = [status], None
    history.quote_history.return_value = QuoteHistory(quotes=[quote], next_offset=None)
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(side_effect=[
            _call("get_booking_status", this_conversation_only=True, offset=0),
            _call("get_quote_history", booking_number=1, offset=0),
            _answer("Your AUD 120.05 quote was accepted."),
        ])
        JoyService(chats, agent, history_tools=history_tools).submit_message(
            chat, text="Which quote did I accept here?", client_message_key="enquiry", customer_id=customer,
        )
    history.booking_statuses.assert_called_once_with(
        customer_id=customer, ticket_type_key="request_clean", conversation_id=chat, limit=2, offset=0,
    )
    history.quote_history.assert_called_once_with(customer_id=customer, ticket_id=ticket, limit=2, offset=0)
    payload = str(api.responses.create.await_args_list[-1].kwargs["input"])
    for fact in ("Hills", "closed", "completed", "accepted", "approved", "AUD", "120.05", "wash"):
        assert fact in payload
    for private in (customer, chat, ticket, address.customer_property_id, address.street_address, quote.quote_id,
                    "private terms", "gate code", "Private gate"):
        assert str(private) not in payload
    chats.get_booking_context.assert_not_called()
    saved = chats.save_assistant_reply.call_args.kwargs
    assert saved["booking_update"] is None and saved["expected_booking_revision"] is None


def test_empty_account_history_and_unknown_booking_never_broaden_a_search(history_tools, history):
    customer = uuid4()
    tools = history_tools(customer, uuid4())
    history.booking_statuses.return_value = [], None
    assert tools.get_booking_status(False, 2) == {"bookings": [], "next_offset": None}
    history.booking_statuses.assert_called_once_with(
        customer_id=customer, ticket_type_key="request_clean", conversation_id=None, limit=2, offset=2,
    )
    for number in (0, -1, 1):
        assert tools.get_quote_history(number, 0) == {"status": "unknown_booking"}
    history.quote_history.assert_not_called()
    history.quote_history.return_value = QuoteHistory(quotes=[], next_offset=None)
    assert tools.get_quote_history(None, 0) == {"quotes": [], "next_offset": None}
    history.quote_history.assert_called_once_with(customer_id=customer, ticket_id=None, limit=2, offset=0)


@pytest.mark.parametrize("guest", [True, False])
def test_unavailable_history_never_saves_an_invented_reply(turn, agent, history_tools, history, guest):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    history.quote_history.side_effect = ValueError("private record details")
    owner = {"guest_session_id": uuid4()} if guest else {"customer_id": uuid4()}
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(return_value=_call("get_quote_history", booking_number=None, offset=0))
        with pytest.raises(JoyUnavailable, match="could not generate"):
            JoyService(chats, agent, history_tools=history_tools).submit_message(
                turn.customer_message.conversation_id, text="My quotes?", client_message_key="quotes", **owner,
            )
    if guest:
        history.quote_history.assert_not_called()
    else:
        history.quote_history.assert_called_once_with(customer_id=owner["customer_id"], ticket_id=None, limit=2, offset=0)
    chats.save_assistant_reply.assert_not_called()


@pytest.mark.parametrize("action", ["select_property", "register_property"])
def test_property_actions_use_server_revision_without_fetching_private_details(turn, agent, action):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(return_value=_answer("Use the property form.", action))
        JoyService(chats, agent).submit_message(
            turn.customer_message.conversation_id, text="Change address", client_message_key="property",
            customer_id=uuid4(),
        )
    chats.get_booking_context.assert_not_called()
    chats.list_properties.assert_not_called()
    chats.select_property.assert_not_called()
    chats.register_property.assert_not_called()
    saved = chats.save_assistant_reply.call_args.kwargs
    assert saved["reply"].action == action and saved["expected_booking_revision"] == turn.booking_revision
    assert saved["booking_update"] is None


@pytest.mark.parametrize("postcode", [None, "2000", "2001"])
def test_review_uses_the_staged_draft_and_verified_property(turn, context, agent, postcode):
    chats = Mock(spec=ConversationService)
    chats.start_turn.return_value = turn
    location = ("AU", postcode) if postcode else None
    chats.get_booking_context.return_value = BookingContext(context.configuration, location)
    changes = _details(screen=True) + [_edit("condition", "unsure", 0)]
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(side_effect=[
            _call("update_booking_draft", changes=[edit.model_dump() for edit in changes]),
            _answer("Please review the request before submitting.", "review_booking"),
        ])
        service = JoyService(chats, agent)
        request = dict(text="Can I proceed?", client_message_key="review", customer_id=uuid4())
        if postcode != "2000":
            with pytest.raises(JoyUnavailable):
                service.submit_message(turn.customer_message.conversation_id, **request)
            chats.save_assistant_reply.assert_not_called()
            return
        service.submit_message(turn.customer_message.conversation_id, **request)
    # Owner assessment can follow customer review. No price or approval is implied.
    saved = chats.save_assistant_reply.call_args.kwargs
    assert saved["reply"].action == "review_booking" and saved["booking_update"] == turn.booking_update
    assert saved["expected_booking_revision"] == 3
