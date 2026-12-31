"""Run the configuration publisher only on fresh, disposable PostgreSQL clusters."""

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from backend_core.db.models import ContextItem, Job, Quote, Ticket, TicketType, Workflow
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.booking import BookingDraft
from backend_core.schemas.ticket import JobPlan
from backend_core.services.booking_service import BookingService
from backend_core.services.ticket_service import TicketService
from setup_config import ConfigSetup

from .test_booking_request import booking_request
from .test_booking_rules import _seed
from .test_input_registration import _customer_property
from .test_ticket import _accept
from .test_trial_booking_rules import trial_draft
from .test_worker_integration import build


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


@pytest.fixture
def postgres_engine(fresh_postgres_engine):
    return fresh_postgres_engine


@pytest.fixture
def directory(tmp_path):
    for folder in ("booking-rules", "workflows", "ticket-types"):
        shutil.copytree(ConfigSetup.DEFAULT_DIRECTORY / folder, tmp_path / folder)
    return tmp_path


@pytest.fixture(autouse=True)
def booking_key(monkeypatch):
    monkeypatch.delenv("BOOKING_TICKET_TYPE_KEY", raising=False)


@pytest.fixture
def command(postgres_engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_engine.url.render_as_string(hide_password=False))
    return ConfigSetup.main


def test_concurrent_first_publication_and_repeat_run(postgres_engine, command):
    def publish():
        result = subprocess.run(
            [sys.executable, "-m", "src.setup_config"], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, timeout=45,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(publish) for _ in range(2)]
    assert first.result() == second.result() == {
        "rules": {"service_rules": 1, "assessment_rules": 1, "pricing_rules": 1},
        "workflows": {"prepare_quote": 1},
        "ticket_types": {"booking": 1},
    }
    with Session(postgres_engine) as session:
        repo = ContextItemRepository(session)
        original = repo.get_booking_rules()
        workflow = session.scalars(select(Workflow)).one()
        ticket_type = session.scalars(select(TicketType)).one()
        assert workflow.is_active and ticket_type.is_active
        assert JobPlan.model_validate(ticket_type.job_plan).jobs[0].workflow_id == workflow.id
        assert command([]) == 0
        assert repo.get_booking_rules().item_ids == original.item_ids
        assert session.scalars(select(Workflow.id)).one() == workflow.id
        assert session.scalars(select(TicketType.id)).one() == ticket_type.id
        assert len(session.scalars(select(ContextItem.id)).all()) == 3


def test_changes_preserve_confirmed_prices_and_plans(postgres_engine, command, directory, trial_draft, build):
    args = ["--directory", str(directory)]
    with Session(postgres_engine) as session, session.begin():
        # A pre-existing inactive draft must never be overwritten.
        repo = ContextItemRepository(session)
        draft_id = repo.create_draft(key="pricing_rules", version=1, content_json={"legacy": True})
    assert command(args) == 0
    with Session(postgres_engine) as session, session.begin():
        assert session.get(ContextItem, draft_id).content_json == {"legacy": True}
        original = ContextItemRepository(session).get_booking_rules()
        workflow_id = session.scalars(select(Workflow.id)).one()
        link = _customer_property(session, uuid4().hex, postcode="2154")
        booking = dict(
            ticket_type_key="booking", customer_id=link.customer_id,
            customer_property_id=link.id, draft=BookingDraft.model_validate(trial_draft),
        )
        first_id = BookingService(session).confirm_booking(**booking, request_key="before").id

    prices = directory / "booking-rules/pricing_rules.json"
    data = json.loads(prices.read_text())
    data["plans"][0]["bathroom_pricing"]["hourly_rate_minor"] = 9600
    prices.write_text(json.dumps(data))
    assert command(args) == 0
    with Session(postgres_engine) as session:
        updated = ContextItemRepository(session).get_booking_rules()
        assert {key for key in updated.item_ids if updated.item_ids[key] != original.item_ids[key]} == {"pricing_rules"}
        assert session.get(ContextItem, updated.item_ids["pricing_rules"]).version == 3
        assert session.scalars(select(Workflow.id)).one() == workflow_id
        assert session.scalars(select(TicketType.version)).one() == 1

    file = directory / "workflows/prepare_quote.json"
    workflow = json.loads(file.read_text())
    workflow["definition"]["steps"][0]["name"] = "Check the booking request"
    file.write_text(json.dumps(workflow))
    assert command(args) == 0
    with Session(postgres_engine) as session, session.begin():
        assert ContextItemRepository(session).get_booking_rules().item_ids == updated.item_ids
        assert not session.get(Workflow, workflow_id).is_active
        current = session.scalars(select(Workflow).where(Workflow.is_active)).one()
        current_id = current.id
        booking_type = session.scalars(select(TicketType).where(TicketType.is_active)).one()
        assert current.version == booking_type.version == 2
        second_id = BookingService(session).confirm_booking(**booking, request_key="after").id

    assert build().poll_once()
    with Session(postgres_engine) as session:
        rows = session.execute(
            select(Job.ticket_id, Job.workflow_id, Quote.total_minor).join(Quote, Quote.ticket_id == Job.ticket_id)
        )
        assert {row.ticket_id: (row.workflow_id, row.total_minor) for row in rows} == {
            first_id: (workflow_id, 15700), second_id: (current_id, 19000),
        }


def test_discovery_order_and_shared_workflow_revisions(postgres_engine, command, directory, monkeypatch, capsys):
    monkeypatch.setenv("BOOKING_TICKET_TYPE_KEY", "custom_booking")
    quote_file = (directory / "workflows/prepare_quote.json").rename(directory / "workflows/offer.json")
    quote = json.loads(quote_file.read_text())
    quote.update(key="make_offer", name="Prepare an offer")
    quote_file.write_text(json.dumps(quote))

    check = quote["definition"]["steps"][0]
    check["transitions"] = {key: "$completed" for key in check["transitions"]}
    check_file = directory / "workflows/check.json"
    workflow = {"key": "check_request", "name": "Check", "definition": {"schema_version": 3, "steps": [check]}}
    check_file.write_text(json.dumps(workflow))

    first = {"name": "Check coverage", "workflow_key": "check_request"}
    second = {"name": "Price the visit", "workflow_key": "make_offer"}
    ticket_file = (directory / "ticket-types/booking.json").rename(directory / "ticket-types/trial.json")
    ticket = {"key": "custom_booking", "name": "Trial", "job_plan": {"jobs": [first, second]}}
    ticket_file.write_text(json.dumps(ticket))
    (directory / "ticket-types/check.json").write_text(json.dumps({
        "key": "check_only", "name": "Check only", "job_plan": {"jobs": [first]},
    }))

    def publish():
        assert command(["--directory", str(directory)]) == 0
        return json.loads(capsys.readouterr().out)

    initial = publish()
    assert initial["workflows"] == {"make_offer": 1, "check_request": 1}
    assert initial["ticket_types"] == {"custom_booking": 1, "check_only": 1}
    with Session(postgres_engine) as session, session.begin():
        ids = {row.key: row.id for row in session.scalars(select(Workflow))}
        accepted = TicketService(session).create_ticket(
            ticket_type_key="custom_booking", request_key="ordered", request_json={},
        )
        ticket_id = accepted.id

    second["name"] = "Make offer"
    ticket_file.write_text(json.dumps(ticket))
    renamed = publish()
    assert renamed["workflows"] == initial["workflows"]
    assert renamed["ticket_types"] == {"custom_booking": 2, "check_only": 1}

    workflow["name"] = "Check service area"
    check_file.write_text(json.dumps(workflow))
    revised = publish()
    assert revised["workflows"] == {"make_offer": 1, "check_request": 2}
    assert revised["ticket_types"] == {"custom_booking": 3, "check_only": 2}
    assert publish() == revised
    with Session(postgres_engine) as session, session.begin():
        TicketRepository(session).initialise_ticket(ticket_id)
        jobs = session.scalars(select(Job).where(Job.ticket_id == ticket_id).order_by(Job.creation_key))
        assert [(job.name, job.workflow_id) for job in jobs] == [
            ("Check coverage", ids["check_request"]), ("Price the visit", ids["make_offer"]),
        ]
        check_id = session.scalar(select(Workflow.id).where(Workflow.key == "check_request", Workflow.is_active))
        assert check_id != ids["check_request"]
        for item in session.scalars(select(TicketType).where(TicketType.is_active)):
            assert JobPlan.model_validate(item.job_plan).jobs[0].workflow_id == check_id


def test_failure_on_ticket_type_rolls_back_the_entire_publication(postgres_engine, owner_admin, command, capsys):
    with owner_admin.begin():
        owner_admin.execute(text("ALTER TABLE neatjoy.ticket_types ADD CONSTRAINT reject_test CHECK (false)"))
    assert command([]) == 1
    assert postgres_engine.url.password not in capsys.readouterr().err
    with Session(postgres_engine) as session:
        for model in (ContextItem, Workflow, TicketType):
            assert session.scalar(select(model.id)) is None


def test_legacy_request_must_pin_rules_before_replacement(postgres_engine, command, booking_request, capsys):
    with Session(postgres_engine) as session, session.begin():
        for item in _seed(session).values():
            item.is_active = True
        case, _ = _accept(session)
        session.get(Ticket, case.ticket_id).request_json = booking_request
    assert command([]) == 1
    assert "legacy booking" in capsys.readouterr().err
    with Session(postgres_engine) as session:
        assert session.scalar(select(ContextItem.id).where(ContextItem.key == "assessment_rules")) is None


@pytest.fixture
def reject(directory, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:secret@127.0.0.1:1/test")

    def check(reason):
        assert ConfigSetup.main(["--directory", str(directory)]) == 1
        error = capsys.readouterr().err
        assert reason in error
        assert "secret" not in error and "database access" not in error

    return check


@pytest.mark.parametrize("path", ["workflows/prepare_quote.json", "ticket-types/booking.json"])
def test_missing_or_duplicate_records(directory, reject, path):
    source = directory / path
    duplicate = source.with_name("duplicate.json")
    shutil.copy(source, duplicate)
    reject("Duplicate key")
    source.unlink()
    duplicate.unlink()
    reject("No JSON files")


def test_booking_key_must_match_flask(monkeypatch, reject):
    monkeypatch.setenv("BOOKING_TICKET_TYPE_KEY", "unknown")
    reject("Missing booking TicketType unknown")


@pytest.mark.parametrize("jobs, reason", [
    ([], "job_plan"),
    ([{"name": " ", "workflow_key": "prepare_quote"}], "name"),
    ([{"name": "Offer", "workflow_key": "unknown"}], "unknown Workflow"),
    ([{"name": "Offer", "workflow_key": "prepare_quote", "workflow_id": str(uuid4())}], "workflow_id"),
])
def test_invalid_job_plan(directory, reject, jobs, reason):
    file = directory / "ticket-types/booking.json"
    ticket = json.loads(file.read_text())
    ticket["job_plan"]["jobs"] = jobs
    file.write_text(json.dumps(ticket))
    reject(reason)


def test_reconciliation_key_is_reserved(directory, reject):
    file = directory / "ticket-types/booking.json"
    ticket = json.loads(file.read_text())
    ticket["key"] = "reconciliation"
    file.write_text(json.dumps(ticket))
    reject("booking.json")


def test_invalid_or_missing_rules(directory, reject):
    file = directory / "booking-rules/service_rules.json"
    data = json.loads(file.read_text())
    data["services"][0]["pricing_plan"] = "unknown"
    file.write_text(json.dumps(data))
    reject("Unknown pricing plan")
    file.unlink()
    reject("service_rules")


@pytest.mark.parametrize("invalid, reason", [
    ("graph", "prepare_quote.json"), ("handler", "Unsupported handler"),
    ("context", "missing required inputs"), ("property", "missing required inputs"),
    ("recovery", "no reconciliation handler"), ("incomplete", "all booking handlers"),
])
def test_invalid_workflow(directory, reject, invalid, reason):
    file = directory / "workflows/prepare_quote.json"
    data = json.loads(file.read_text())
    steps = data["definition"]["steps"]
    step = steps[0]
    if invalid == "graph":
        step["transitions"]["valid"] = "missing"
    elif invalid == "handler":
        step["handler"] = "missing"
    elif invalid == "property":
        step["inputs"].pop(1)
    elif invalid == "recovery":
        step["recovery"] = {"policy": "reconcile"}
    elif invalid == "incomplete":
        steps.pop()
    else:
        step["inputs"].pop()
    file.write_text(json.dumps(data))
    reject(reason)
