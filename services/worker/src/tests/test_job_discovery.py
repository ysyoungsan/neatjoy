"""Discover work from committed progress without changing any execution rows."""
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_discovery import JobDiscoveryRepository

from .test_job_attempt_integration import (
    _claim, _end, _expire_lease, _finish_steps, _manual_block, _new_claim_case,
    _seed_unclaimed_job, _snapshot, unclaimed_job,
)
from .test_job_resumption import _custom_case, _discover, _input_wait, _next, _repair, _resume


@pytest.mark.parametrize("limit", [None, False, 0, -1, 1.5, "1"])
def test_invalid_limit_never_reads(limit):
    session = Mock(spec=Session)
    with pytest.raises(ValueError, match="limit"):
        JobDiscoveryRepository(session).discover_jobs(limit=limit)
    session.execute.assert_not_called()


def test_invalid_cursor_or_missing_transaction_rejected():
    session = Mock(spec=Session)
    session.in_transaction.return_value = False
    repository = JobDiscoveryRepository(session)
    with pytest.raises(TypeError, match="after_ticket_id"):
        repository.discover_jobs(limit=1, after_ticket_id=1)
    with pytest.raises(RuntimeError, match="transaction"):
        repository.discover_jobs(limit=1)
    session.execute.assert_not_called()


def test_repeat_discovery_returns_only_claim_arguments_without_writing(db_session, unclaimed_job):
    case = unclaimed_job
    before = _snapshot(db_session, case)
    expected = dict(ticket_id=case.ticket_id, job_id=case.job_id, expected_state_version=1,
                    expected_previous_attempt_id=None, wait_response_id=None)
    assert _discover(db_session, case) == _discover(db_session, case) == expected
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("unclaimed_job", [True], indirect=True)
@pytest.mark.parametrize("stop", ["completed", "declined", "failed", "waiting"])
def test_successor_requires_saved_success_and_release(db_session, unclaimed_job, stop):
    case = unclaimed_job
    assert _discover(db_session, case)["job_id"] == case.job_id
    with db_session.begin():
        _claim(db_session, case)
    result, error = _finish_steps(db_session, case, 2, stopping=stop)
    assert _discover(db_session, case) is None
    with db_session.begin():
        _end(db_session, case, result.state_version, error)
    candidate = _discover(db_session, case)
    if stop == "completed":
        assert candidate == dict(ticket_id=case.ticket_id, job_id=case.next_job().job_id,
                                 expected_state_version=6, expected_previous_attempt_id=None,
                                 wait_response_id=None)
    else:
        assert candidate is None


@pytest.mark.parametrize("reason", [
    "reopened", "closed", "wrong_ticket", "wrong_plan", "bad_state", "blocked",
    "live_attempt", "expired_attempt", "missing_resolution", "unowned_running",
])
def test_ineligible_latest_progress_cannot_fall_back_to_idle(db_session, unclaimed_job, reason):
    case = unclaimed_job
    with db_session.begin():
        if reason == "blocked":
            ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
        elif reason in ("live_attempt", "expired_attempt", "missing_resolution"):
            _claim(db_session, case)
            if reason == "expired_attempt":
                _expire_lease(db_session, case)
            if reason == "missing_resolution":
                _repair(db_session, case)
                db_session.get(JobAttempt, case.attempt_id).recovery_json = None
        else:
            data = case.initial_state.model_dump(mode="json")
            if reason == "reopened":
                data["ticket"]["status"] = "open"
            elif reason == "closed":
                data["ticket"].update(status="closed", closure_reason="cancelled")
            elif reason == "wrong_ticket":
                data["ticket"]["id"] = str(uuid4())
            elif reason == "wrong_plan":
                data["jobs"][0]["workflow_id"] = str(uuid4())
            elif reason == "bad_state":
                data["jobs"] = []
            else:
                data["jobs"][0]["status"] = "running"
            db_session.add(State(ticket_id=case.ticket_id, version=2, data=data))
    before = _snapshot(db_session, case)
    assert _discover(db_session, case) is None
    assert _snapshot(db_session, case) == before


def _consecutive_cases(cursor, count):
    # Consecutive UUIDs isolate this range even if the test DB has other Tickets.
    for offset in range(1, count + 1):
        case = replace(_new_claim_case(), ticket_id=UUID(int=cursor.int + offset))
        case.initial_state.ticket.id = case.ticket_id
        yield case


def test_page_cursor_advances_over_invalid_tickets_in_saved_order(db_session):
    cursor = uuid4()
    cases = list(_consecutive_cases(cursor, 4))
    with db_session.begin():
        for case in cases:
            _seed_unclaimed_job(db_session, case)
        for case in cases[:2]:
            data = case.initial_state.model_dump(mode="json")
            data["jobs"] = []
            db_session.add(State(ticket_id=case.ticket_id, version=2, data=data))

    repository = JobDiscoveryRepository(db_session)
    with db_session.begin():
        first = repository.discover_jobs(limit=2, after_ticket_id=cursor)
        assert first.candidates == () and first.next_after_ticket_id == cases[1].ticket_id
        second = repository.discover_jobs(limit=2, after_ticket_id=first.next_after_ticket_id)
        assert [c["ticket_id"] for c in second.candidates] == [c.ticket_id for c in cases[2:]]
        together = repository.discover_jobs(limit=4, after_ticket_id=cursor)
        assert together.candidates == second.candidates


def test_batch_pairs_each_wait_with_its_own_response_and_skips_ambiguous_waits(db_session):
    cursor = uuid4()
    cases = list(_consecutive_cases(cursor, 5))
    responses = []
    with db_session.begin():
        for case in cases:
            case.workflow.steps[0].type = "input_request"
            _seed_unclaimed_job(db_session, case)
        for case in cases[:4]:
            responses.append(_input_wait(db_session, case))
        db_session.get(InputRequest, responses[1]).status = "pending"
        ambiguous = db_session.get(InputRequest, responses[2])
        db_session.add(InputRequest(step_run_id=ambiguous.step_run_id, question="Another question"))

    with db_session.begin():
        page = JobDiscoveryRepository(db_session).discover_jobs(limit=5, after_ticket_id=cursor)
    assert [(c["ticket_id"], c["wait_response_id"]) for c in page.candidates] == [
        (cases[0].ticket_id, responses[0]), (cases[3].ticket_id, responses[3]), (cases[4].ticket_id, None),
    ]


def test_wait_response_disappears_when_evidence_changes_without_new_state(db_session):
    with db_session.begin():
        case = _custom_case(db_session, {"type": "input_request"})
        response = _input_wait(db_session, case)
    candidate = _discover(db_session, case)
    assert candidate["wait_response_id"] == response
    with db_session.begin():
        db_session.get(InputRequest, response).status = "cancelled"
    assert _discover(db_session, case) is None
    with pytest.raises(ValueError, match="valid response"):
        with db_session.begin():
            _resume(db_session, _next(case), candidate["expected_previous_attempt_id"],
                    candidate["expected_state_version"], candidate["wait_response_id"])
    assert len(_snapshot(db_session, case)["job_attempts"]) == 1


def test_latest_attempt_changes_at_the_same_snapshot(db_session, unclaimed_job):
    case = unclaimed_job
    second = _next(case)
    with db_session.begin():
        _claim(db_session, case)
        _repair(db_session, case)
    old = _discover(db_session, case)
    with db_session.begin():
        _resume(db_session, second, case.attempt_id, 2)
        _repair(db_session, second)
    new = _discover(db_session, case)
    assert old["expected_state_version"] == new["expected_state_version"] == 2
    assert old["expected_previous_attempt_id"] == case.attempt_id
    assert new["expected_previous_attempt_id"] == second.attempt_id
    with pytest.raises(ValueError, match="Previous JobAttempt mismatch"):
        with db_session.begin():
            _resume(db_session, _next(case), old["expected_previous_attempt_id"], 2)
