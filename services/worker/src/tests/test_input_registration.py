"""Check Worker input registration and scoped reads on disposable PostgreSQL."""

from dataclasses import replace
from typing import get_args
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import (
    Approval, ContextItem, Customer, CustomerProperty, JobOutput, Property, Ticket,
)
from backend_core.schemas.workflow import InputSource, StepResult
from executors.step_executor import MISSING_INPUT
from schemas import StepExecutionContext, StepIdentity
from services.input_registration import InputResolverFactory

from .test_job_attempt_integration import _claim, _end
from .test_job_resumption import (
    _custom_case, _declaration, _finish, _input_wait, _next, _quote, _reference, _resume, _start,
)


def test_builds_independent_maps_without_opening_sessions_or_calling_resolvers():
    factory, custom = Mock(), Mock()
    first = InputResolverFactory(factory).build({"ticket": custom})
    second = InputResolverFactory(factory).build()
    assert set(first) == set(second) == set(get_args(InputSource))
    assert first["ticket"] is custom and second["ticket"] is not custom
    factory.assert_not_called()
    custom.assert_not_called()


@pytest.mark.parametrize("overrides,error", [({"unknown": Mock()}, ValueError), ({"ticket": None}, TypeError)])
def test_rejects_invalid_overrides_at_startup(overrides, error):
    with pytest.raises(error):
        InputResolverFactory(Mock()).build(overrides)


@pytest.fixture
def readers(db_session):
    return Mock(side_effect=lambda: Session(db_session.get_bind(), join_transaction_mode="create_savepoint"))


def _context(case, started, response_id=None):
    job = next(job for job in started.state_data.jobs if job.id == case.job_id)
    step = next(step for step in job.steps if step.step_run_id == started.step_run_id)
    return StepExecutionContext(
        state_data=started.state_data, state_version=started.state_version,
        identity=StepIdentity(case.ticket_id, job.id, case.attempt_id, started.step_run_id, step.key, started.operation_key),
        lease_token=case.lease_token, wait_response_id=response_id,
    )


def _customer_property(session, suffix, *, postcode="2000"):
    customer = Customer(auth_user_id=uuid4(), name="Test", email=f"{suffix}@example.com")
    address = Property(street_address="1 Test St", suburb="Test", postcode=postcode, region="NSW")
    session.add_all([customer, address])
    session.flush()
    link = CustomerProperty(customer_id=customer.id, property_id=address.id, role="owner")
    session.add(link)
    session.flush()
    return link


def _link_property(session, case, *, postcode="2000"):
    link = _customer_property(session, case.suffix, postcode=postcode)
    session.get(Ticket, case.ticket_id).customer_property_id = link.id


def test_resolves_linked_records_and_reuses_only_the_attempts_pinned_context(db_session, readers):
    with db_session.begin():
        key = f"pricing_{uuid4().hex}"
        service_key = f"service_{uuid4().hex}"
        case = _custom_case(db_session, {"inputs": [
            {"source": "context", "key": key}, {"source": "context", "key": service_key},
        ]})
        pinned = ContextItem(key=key, version=1, kind="rule", content_json={"price": 1}, is_active=True)
        service = ContextItem(key=service_key, version=3, kind="rule", content_json={"included": True}, is_active=True)
        db_session.add_all([pinned, service])
        _link_property(db_session, case)
        _claim(db_session, case)
        context = _context(case, _start(db_session, case, 2))
        pinned.is_active = False
        db_session.add(ContextItem(key=key, version=2, kind="rule", content_json={"price": 2}, is_active=True))

    inputs = InputResolverFactory(readers).build()
    inputs["context"](key, context)["price"] = 100
    assert inputs["context"](key, context) == {"price": 1}
    assert inputs["context"](service_key, context) == {"included": True}
    readers.assert_called_once()
    resumed = context.model_copy(update={"identity": replace(context.identity, job_attempt_id=uuid4())})
    assert inputs["context"](key, resumed) == {"price": 1}
    assert readers.call_count == 2
    assert inputs["database"]("customer", context).email == f"{case.suffix}@example.com"
    assert inputs["database"]("property", context).street_address == "1 Test St"


def test_input_request_uses_only_the_reserved_response_for_this_job(db_session, readers):
    with db_session.begin():
        case = _custom_case(db_session, {"type": "input_request"})
        response = _input_wait(db_session, case)
        other = _input_wait(db_session, _custom_case(db_session, {"type": "input_request"}))
        resumed = _next(case)
        _resume(db_session, resumed, case.attempt_id, 4, response)
        context = _context(resumed, _start(db_session, resumed, 5), response)
    resolve = InputResolverFactory(readers).build()["input_request"]
    assert resolve("answer", context) == "Yes"
    assert resolve("missing", context) is MISSING_INPUT
    with pytest.raises(ValueError, match="resumed Step"):
        resolve("answer", context.model_copy(update={"wait_response_id": other}))


def test_approval_uses_the_reserved_decision_and_rechecks_quote_revision(db_session, readers):
    with db_session.begin():
        case = _custom_case(db_session, {"outputs": [_declaration("Quote")]},
                            {"type": "approval", "outputs": [_declaration("Approval")]})
        quote = _quote(db_session, case)
        _claim(db_session, case)
        _finish(db_session, case, _start(db_session, case, 2), StepResult(
            status="completed", outcome="valid", outputs={"quote": _reference("Quote", quote)},
        ))
        started = _start(db_session, case, 4, 1)
        now = db_session.scalar(select(func.clock_timestamp()))
        approval = Approval(
            id=uuid4(), ticket_id=case.ticket_id, requested_by_step_run_id=started.step_run_id,
            target_type="Quote", target_id=quote.id, decision_maker="customer",
            requested_at=now, decided_at=now, decision="declined",
        )
        db_session.add(approval)
        saved = _finish(db_session, case, started, StepResult(
            status="waiting", outputs={"approval": _reference("Approval", approval)},
        ))
        _end(db_session, case, saved.state_version)
        resumed = _next(case)
        claim = _resume(db_session, resumed, case.attempt_id, saved.state_version, approval.id)
        context = _context(resumed, _start(db_session, resumed, claim.state_version, 1), approval.id)
    inputs = InputResolverFactory(readers).build()
    assert inputs["approval"]("decision", _context(case, started)) is MISSING_INPUT
    assert inputs["approval"]("decision", context) == "declined"
    assert inputs["output"]("approval", context).id == context.wait_response_id
    with db_session.begin():
        _quote(db_session, case, 2)
    with pytest.raises(ValueError, match="no longer valid"):
        inputs["approval"]("decision", context)


def test_output_rejects_cross_ticket_references_and_unconfigured_files(db_session, readers):
    with db_session.begin():
        case = _custom_case(db_session)
        other_quote = _quote(db_session, _custom_case(db_session))
        _claim(db_session, case)
        started = _start(db_session, case, 2)
        context = _context(case, started)
        for key, kind, value in [
            ("quote", "reference", _reference("Quote", other_quote)),
            ("document", "file", {"bucket": "private", "path": "file.pdf"}),
        ]:
            output_id = uuid4()
            db_session.add(JobOutput(id=output_id, job_id=case.job_id, key=key, type=kind, value_json=value,
                                     produced_by_step_run_id=started.step_run_id))
            context.state_data.outputs[key] = output_id
    resolve = InputResolverFactory(readers).build()["output"]
    with pytest.raises(LookupError, match="Referenced record not found"):
        resolve("quote", context)
    with pytest.raises(ValueError, match="storage"):
        resolve("document", context)
