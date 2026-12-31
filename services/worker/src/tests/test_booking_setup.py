"""Run the booking publisher only on fresh, disposable PostgreSQL clusters."""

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
from backend_core.schemas.booking import BookingDraft
from backend_core.schemas.ticket import JobPlan
from backend_core.services.booking_service import BookingService
from setup_booking import BookingSetup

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
    source = BookingSetup.DEFAULT_DIRECTORY
    shutil.copytree(source / "booking-rules", tmp_path / "booking-rules")
    shutil.copy(source / "prepare-quote.json", tmp_path)
    return tmp_path


@pytest.fixture
def command(postgres_engine, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", postgres_engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("BOOKING_TICKET_TYPE_KEY", "test_booking")
    return BookingSetup.main


def test_concurrent_first_publication_and_repeat_run(postgres_engine, command):
    def publish():
        result = subprocess.run(
            [sys.executable, "-m", "src.setup_booking"], cwd=Path(__file__).resolve().parents[2],
            capture_output=True, text=True, timeout=45,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(publish) for _ in range(2)]
    assert first.result() == second.result() == {
        "rules": {"service_rules": 1, "assessment_rules": 1, "pricing_rules": 1},
        "workflow": {"key": "prepare_quote", "version": 1},
        "ticket_type": {"key": "test_booking", "version": 1},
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
            ticket_type_key="test_booking", customer_id=link.customer_id,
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

    file = directory / "prepare-quote.json"
    workflow = json.loads(file.read_text())
    workflow["steps"][0]["name"] = "Check the booking request"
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


@pytest.mark.parametrize("invalid", ["missing", "rules", "graph", "handler", "context", "property", "recovery"])
def test_invalid_files_rejected_before_connecting(invalid, directory, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:secret@127.0.0.1:1/test")
    if invalid == "missing":
        (directory / "booking-rules/assessment_rules.json").unlink()
    elif invalid == "rules":
        file = directory / "booking-rules/service_rules.json"
        data = json.loads(file.read_text())
        data["services"][0]["pricing_plan"] = "unknown"
        file.write_text(json.dumps(data))
    else:
        file = directory / "prepare-quote.json"
        data = json.loads(file.read_text())
        step = data["steps"][0]
        if invalid == "graph":
            step["transitions"]["valid"] = "missing"
        elif invalid == "handler":
            step["handler"] = "missing"
        elif invalid == "property":
            step["inputs"].pop(1)
        elif invalid == "recovery":
            step["recovery"] = {"policy": "reconcile"}
        else:
            step["inputs"].pop()
        file.write_text(json.dumps(data))
    assert BookingSetup.main(["--directory", str(directory)]) == 1
    error = capsys.readouterr().err
    assert error and "secret" not in error and "database access" not in error
