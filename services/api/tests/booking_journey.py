"""Flask side of the disposable Worker lifecycle test, run with the API interpreter."""

import json
import sys
from contextlib import closing, contextmanager
from functools import partial
from time import time
from unittest.mock import AsyncMock, patch
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models import Approval
from backend_core.repositories.ticket_event import TicketRecipient
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.services.authentication_service import AuthenticationService
from src.app import app
from src.schemas import SyncEvent
from test_booking_tools import _answer, _call, _edit


class BookingJourney:
    def __init__(self, customer: str, owner: str):
        expires_at = int(time()) + 300
        identities = {
            "customer": VerifiedIdentity(UUID(customer), "customer@example.test", "aal1", frozenset({"otp"}), expires_at),
            "owner": VerifiedIdentity(UUID(owner), "owner@example.test", "aal2", frozenset({"password", "totp"}), expires_at),
        }
        app.extensions["authentication_service"] = AuthenticationService(
            partial(Session, app.extensions["database_engine"]), identities.__getitem__,
        )
        self.client = app.test_client()

    @contextmanager
    def event_stream(self, actor):
        headers = {"Authorization": f"Bearer {actor}", "Accept": "text/event-stream"}
        with closing(self.client.get(f"/events/{actor}", headers=headers, buffered=False)) as response:
            assert response.status_code == 200 and response.mimetype == "text/event-stream"
            stream = (frame.decode() for frame in response.response)
            assert next(stream) == SyncEvent(schema_version=1).encode()
            yield stream

    def _request(self, path, *, actor=None, body=None, method="POST", status=200):
        headers = {"Authorization": f"Bearer {actor}"} if actor else {}
        response = self.client.open(path, method=method, headers=headers, json=body)
        assert response.status_code == status, (path, response.status_code, response.json)
        return response.json

    def _message(self, path, key, text, responses, *, actor=None, expected_results=()):
        body = {"text": text, "client_message_key": key}
        with patch("src.clients.joy_client.AsyncOpenAI") as provider:
            api = provider.return_value.__aenter__.return_value
            api.responses.create = AsyncMock(side_effect=responses)
            turn = self._request(path, body=body, actor=actor)
            assert self._request(path, body=body, actor=actor) == turn
            assert api.responses.create.await_count == len(responses)
            if expected_results:
                inputs = api.responses.create.await_args_list[-1].kwargs["input"]
                results = [item["output"] for item in inputs if item.get("type") == "function_call_output"]
                for result, facts in zip(results, expected_results, strict=True):
                    for field, value in facts.items():
                        assert f"{field!r}: {value!r}" in result, (field, value, result)
                    assert "1 Test St" not in result and "ticket_id" not in result and "quote_id" not in result
        return turn["assistant_message"]["content_json"]

    def _ask_joy(self, booking, ticket, quote):
        status = ticket["status"]
        decision = quote["decision"] if quote else None
        booking_facts = dict(
            status=status, closure_reason=ticket["closure_reason"], suburb=ticket["property"]["suburb"], booking_number=1,
        )
        quote_facts = {"quotes": []}
        if quote:
            quote_facts = dict(
                booking_number=1, status=quote["status"], decision=decision, currency=quote["currency"],
                amount=f"{quote['total_minor'] / 100:.2f}", revision=quote["revision"],
            )
        reply = self._message(
            f"/conversations/{booking['conversation_id']}/messages",
            f"history-{status}-{bool(quote)}-{decision}", "What is the status of my request and quote here?",
            [_call("get_booking_status", this_conversation_only=True, offset=0),
             _call("get_quote_history", booking_number=1, offset=0), _answer("Here is your latest update.")],
            actor="customer", expected_results=(booking_facts, quote_facts),
        )
        assert reply["action"] == "none"

    def _check_history(self, booking, status, *, offer=None, decision=None):
        ticket_id = booking["ticket_id"]
        ticket = self._request(f"/tickets/{ticket_id}/status", method="GET", actor="customer")
        assert ticket["ticket_id"] == ticket_id and ticket["status"] == status
        assert set(ticket) == {"ticket_id", "status", "closure_reason", "submitted_at", "updated_at", "property"}
        expected_reason = "completed" if decision == "approved" else "declined"
        assert ticket["closure_reason"] == (expected_reason if status == "closed" else None)

        history = self._request(f"/quotes/history?ticket_id={ticket_id}", method="GET", actor="customer")
        assert history == self._request("/quotes/history", method="GET", actor="customer")
        if offer is None:
            assert history == {"quotes": [], "next_offset": None}
            self._ask_joy(booking, ticket, None)
            return
        quote, = history["quotes"]
        for key in ("ticket_id", "quote_id", "property", "revision", "scope", "terms", "total_minor", "currency", "expires_at"):
            assert quote[key] == offer[key]
        assert quote["property"] == ticket["property"]
        assert quote["decision"] == decision and (quote["decided_at"] is None) == (decision is None)
        final = "accepted" if decision == "approved" else "declined"
        assert quote["status"] == (final if status == "closed" else "offered")
        self._ask_joy(booking, ticket, quote)

    def submit(self, buildup):
        self._request("/guest-session", status=204)
        chat = self._request("/conversations", status=201)["id"]
        path = f"/conversations/{chat}"
        changes = [
            _edit("service", "bathroom_cleaning"), _edit("frequency", "one_off"), _edit("bathroom_count", 2),
            _edit("screen", True, 0), _edit("buildup", buildup, 0), _edit("screen", False, 1),
        ]
        batch = [change.model_dump() for change in changes]
        batch.append(dict(operation="set", scope="booking", key="access", bathroom_index=None, value=False))
        invitation = self._message(
            f"{path}/messages", "quote",
            f"One-off quote for two bathrooms. No access restrictions. The first screen has {buildup} buildup. "
            "The second bathroom has no screen.",
            [_call("list_services"), _call("update_booking_draft", changes=batch),
             _answer("Please verify your email.", "request_sign_in")],
        )
        assert invitation["action"] == "request_sign_in"
        self._request(f"{path}/booking/review", method="GET", status=401)
        self._request("/auth/customer/sign-in/complete", actor="customer", body={"name": "Alex"})
        self._request(f"{path}/messages", method="GET", status=401)
        history = self._request(f"{path}/messages", method="GET", actor="customer")
        assert history["messages"][-1]["content_json"] == invitation
        properties = self._request(f"{path}/properties", actor="customer", method="GET")
        assert properties["booking_revision"] == 1
        address = dict(street_address="1 Test St", suburb="Test", region="NSW", postcode="2000", role="tenant")
        selection = self._request(f"{path}/properties", actor="customer", body={
            "property": address, "booking_revision": properties["booking_revision"],
        })
        action = self._message(
            f"{path}/messages", "review", "Can I review my request?",
            [_call("get_booking_progress"), _answer("Review the details.", "review_booking")], actor="customer",
        )
        assert action["action"] == "review_booking"
        review = self._request(f"{path}/booking/review", actor="customer", method="GET")
        assert review["booking_revision"] == action["booking_revision"] == selection["booking_revision"]
        assert review["property"]["customer_property_id"] == selection["selected_customer_property_id"]
        assert review["assessment"]["bathrooms"][0]["answers"]["buildup"] == buildup
        assert review["owner_review_required"] == (buildup == "heavy")
        confirmation = {key: review[key] for key in ("booking_revision", "review_key")}
        receipt = self._request(f"{path}/booking/confirm", actor="customer", body=confirmation)
        assert self._request(f"{path}/booking/confirm", actor="customer", body=confirmation) == receipt
        assert self._request("/quotes/pending", method="GET", actor="customer")["quotes"] == []
        booking = {"conversation_id": chat, "ticket_id": receipt["ticket_id"], "confirmation": confirmation}
        self._check_history(booking, "submitted")
        cleared = self._request(f"{path}/properties", actor="customer", method="GET")
        assert cleared["selected_customer_property_id"] is None
        assert cleared["booking_revision"] == review["booking_revision"] + 1
        return booking

    def decide(self, actor, decision, booking, previous=None):
        customer = actor == "customer"
        listing, key = ("/quotes/pending", "quotes") if customer else ("/owner-reviews/pending", "reviews")
        ticket_id = booking["ticket_id"]
        page = self._request(listing, method="GET", actor=actor)
        empty = {key: [], "next_offset": None}
        if previous is None:
            item, = page[key]
            assert page == self._request(f"{listing}?ticket_id={ticket_id}", method="GET", actor=actor)
            assert item["ticket_id"] == ticket_id and item["property"]["postcode"] == "2000"
            assert "configuration" not in item and "request_json" not in item
            if not customer:
                assert item["assessment"]["bathrooms"][0]["answers"]["buildup"] == "heavy"
                assert self._request("/quotes/pending", method="GET", actor="customer")["quotes"] == []
        else:
            assert page == empty
            item = previous
        if previous is None:
            self._check_history(booking, "in_progress", offer=item if customer else None)
        else:
            self._check_history(booking, "closed", offer=item, decision=decision)
        target = f"quotes/{item['quote_id']}/approvals" if customer else "owner-reviews"
        path = f"/tickets/{ticket_id}/{target}/{item['approval_id']}/decision"
        body = {"decision": decision}
        events = app.extensions["ticket_event_service"]
        auth = app.extensions["authentication_service"]
        recipient = TicketRecipient(actor, auth.require_customer(actor) if customer else auth.require_business_owner(actor))
        sync = SyncEvent(schema_version=1).encode()
        notify = events.sync_after_decision
        observed = []

        def check_commit(target):
            # A different connection must already see the decision when Flask sends the update.
            with Session(app.extensions["database_engine"]) as session:
                observed.append((target, session.get(Approval, UUID(item["approval_id"])).decision))
            notify(target)

        with self.event_stream(actor) as stream, patch.object(events, "sync_after_decision", check_commit):
            if previous is None and not customer:
                with app.extensions["ticket_events"].running():
                    frame = next(stream)
                    assert frame.startswith("event: approval_request\n")
                    assert json.loads(frame.split("data: ")[1]) == {
                        "schema_version": 1, "ticket_id": ticket_id, "approval_id": item["approval_id"],
                    }
            result = self._request(path, actor=actor, body=body)
            assert result == {"approval_id": item["approval_id"], "decision": decision}
            if previous is None:
                assert next(stream) == sync
            assert self._request(path, actor=actor, body=body) == result
            opposite = "declined" if decision == "approved" else "approved"
            self._request(path, actor=actor, body={"decision": opposite}, status=409)
            assert observed == ([(recipient, decision)] if previous is None else [])
        assert self._request(listing, method="GET", actor=actor) == empty
        if previous is None and customer:
            self._check_history(booking, "in_progress", offer=item, decision=decision)
        confirm = f"/conversations/{booking['conversation_id']}/booking/confirm"
        receipt = self._request(confirm, actor="customer", body=booking["confirmation"])
        assert receipt == {"ticket_id": booking["ticket_id"]}
        return item


if __name__ == "__main__":
    scenario = json.load(sys.stdin)
    journey = BookingJourney(scenario["customer"], scenario["owner"])
    result = journey.submit(scenario["buildup"]) if "buildup" in scenario else journey.decide(**scenario["approval"])
    print(json.dumps(result))
