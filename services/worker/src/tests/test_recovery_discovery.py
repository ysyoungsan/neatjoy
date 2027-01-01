"""Recovery discovery reads candidates without acquiring execution ownership."""

import os
from datetime import timedelta, timezone
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend_core.db.models import JobAttempt, State, Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.recovery import RecoveryCandidate, RecoveryRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from flows.job_flow import JobFlow
from services.job_recovery import JobRecoveryService

from .test_job_attempt_integration import (
    _claim, _end, _expire_lease, _finish_steps, _new_claim_case, _seed_unclaimed_job,
    _snapshot, unclaimed_job,
)
from .test_job_discovery import _consecutive_cases
from .test_job_resumption import _start


def _discover(session, case):
    # Isolate this Ticket even when the cluster contains other expired Attempts.
    page = JobRecoveryService(session, Mock()).discover_candidates(
        limit=1, after_ticket_id=UUID(int=case.ticket_id.int - 1),
    )
    return next((c for c in page.candidates if c.ticket_id == case.ticket_id), None)


def _block(session, case, policy="retry", *, delay=None):
    now = session.scalar(select(func.clock_timestamp()))
    return ExecutionBlock(
        id=uuid4(), policy=policy, job_id=case.job_id, step_key="validate_request",
        source_step_run_id=uuid4() if policy == "reconcile" else None,
        error=ErrorData(code="lease_expired", message="Interrupted execution."),
        created_at=now - timedelta(minutes=1),
        not_before=now + timedelta(seconds=delay) if delay is not None else None,
    )


@pytest.mark.parametrize("limit", [None, False, 0, -1, 1.5, "1"])
def test_invalid_limit_never_reads(limit):
    session = Mock(spec=Session)
    with pytest.raises(ValueError, match="limit"):
        RecoveryRepository(session).discover_candidates(limit=limit)
    session.execute.assert_not_called()


def test_invalid_cursor_or_missing_transaction_rejected(db_session):
    repo = RecoveryRepository(db_session)
    with pytest.raises(TypeError, match="after_ticket_id"):
        repo.discover_candidates(limit=1, after_ticket_id="bad")
    with pytest.raises(RuntimeError, match="transaction"):
        repo.discover_candidates(limit=1)


@pytest.mark.parametrize("phase", ["before_step", "during_step", "saved_result"])
def test_only_expired_unfinished_attempts_are_discovered_without_writes(db_session, unclaimed_job, phase):
    case = unclaimed_job
    with db_session.begin():
        assert _discover(db_session, case) is None
        _claim(db_session, case)
        if phase == "during_step":
            _start(db_session, case, 2)
    if phase == "saved_result":
        _finish_steps(db_session, case, 2)
    with db_session.begin():
        assert _discover(db_session, case) is None
        _expire_lease(db_session, case)
    before = _snapshot(db_session, case)
    with db_session.begin():
        expected = RecoveryCandidate(case.ticket_id, "expired_attempt", job_attempt_id=case.attempt_id)
        assert _discover(db_session, case) == _discover(db_session, case) == expected
    assert _snapshot(db_session, case) == before


def test_rolled_back_release_can_be_rediscovered_and_committed_once(db_session, unclaimed_job):
    case = unclaimed_job
    service = JobRecoveryService(db_session, JobFlow().determine_eligible_step)
    with db_session.begin():
        claim = _claim(db_session, case)
        _expire_lease(db_session, case)
    with db_session.begin():
        candidate = _discover(db_session, case)
    args = dict(ticket_id=candidate.ticket_id, job_attempt_id=candidate.job_attempt_id,
                expected_state_version=claim.state_version)
    release = service.finalise_expired_attempt_without_running_step
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="rollback"), db_session.begin():
        release(**args)
        assert _discover(db_session, case) is None
        raise RuntimeError("rollback")
    assert _snapshot(db_session, case) == before

    with db_session.begin():
        assert _discover(db_session, case) == candidate
        release(**args)
    after = _snapshot(db_session, case)
    with db_session.begin():
        assert _discover(db_session, case) is None
    with pytest.raises(ValueError, match="recovery_not_required"), db_session.begin():
        release(**args)
    assert _snapshot(db_session, case) == after


def test_ended_attempt_is_ignored_even_when_lease_time_has_passed(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
    result, _ = _finish_steps(db_session, case, 2)
    with db_session.begin():
        _end(db_session, case, result.state_version)
        _expire_lease(db_session, case)
        assert _discover(db_session, case) is None


@pytest.mark.parametrize("policy", ["retry", "reconcile"])
@pytest.mark.parametrize("delay", [None, -1, 0, 300])
def test_block_uses_database_time_and_retains_exact_identity(db_session, unclaimed_job, policy, delay):
    case = unclaimed_job
    with db_session.begin():
        block = _block(db_session, case, policy, delay=delay)
        payload = block.model_dump(mode="json")
        if block.not_before is not None:
            payload["not_before"] = block.not_before.astimezone(timezone(timedelta(hours=11))).isoformat()
        db_session.get(Ticket, case.ticket_id).execution_block = payload
    before = _snapshot(db_session, case)
    with db_session.begin():
        candidate = _discover(db_session, case)
        if delay == 300:
            assert candidate is None
        else:
            assert candidate == RecoveryCandidate(case.ticket_id, policy, block_id=block.id)
    assert _snapshot(db_session, case) == before


@pytest.mark.parametrize("fault", ["manual", "missing_id", "bad_time", "missing_source", "bad_policy"])
def test_ineligible_blocks_stay_on_hold(db_session, unclaimed_job, fault):
    case = unclaimed_job
    with db_session.begin():
        payload = _block(db_session, case, "reconcile").model_dump(mode="json")
        if fault == "manual":
            payload["policy"] = "manual"
        elif fault == "missing_id":
            del payload["id"]
        elif fault == "bad_time":
            payload["not_before"] = "not a timestamp"
        elif fault == "missing_source":
            del payload["source_step_run_id"]
        else:
            payload["policy"] = "unknown"
        db_session.get(Ticket, case.ticket_id).execution_block = payload
    with db_session.begin():
        assert _discover(db_session, case) is None
        assert db_session.get(Ticket, case.ticket_id).execution_block == payload


def test_existing_block_and_unfinished_attempt_cannot_bypass_each_other(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
        ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _block(db_session, case))
        assert _discover(db_session, case) is None
        _expire_lease(db_session, case)
        assert _discover(db_session, case) is None


def test_automatic_block_cannot_fall_back_to_an_earlier_open_snapshot(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _block(db_session, case))
        assert _discover(db_session, case).kind == "retry"
        data = case.initial_state.model_dump(mode="json")
        data["ticket"].update(status="closed", closure_reason="cancelled")
        db_session.add(State(ticket_id=case.ticket_id, version=2, data=data))
    with db_session.begin():
        assert _discover(db_session, case) is None


def test_conflicting_attempts_never_compete_with_a_live_lease_or_duplicate_a_ticket(db_session, unclaimed_job):
    case = unclaimed_job
    with db_session.begin():
        _claim(db_session, case)
        _expire_lease(db_session, case)
        now = db_session.scalar(select(func.clock_timestamp()))
        other = JobAttempt(
            job_id=case.job_id, attempt_no=2, worker_id="other", status="running", started_at=now,
            lease_token=uuid4(), lease_expires_at=now + timedelta(minutes=1),
        )
        db_session.add(other)
        db_session.flush()
        assert _discover(db_session, case) is None
        other.lease_expires_at = now
        db_session.flush()
        page = RecoveryRepository(db_session).discover_candidates(
            limit=2, after_ticket_id=UUID(int=case.ticket_id.int - 1),
        )
        assert [c.ticket_id for c in page.candidates].count(case.ticket_id) == 1


def test_empty_page_advances_to_mixed_candidates_in_ticket_order(db_session):
    cursor = uuid4()
    bad, delayed, expired, due = _consecutive_cases(cursor, 4)
    with db_session.begin():
        for case in (bad, delayed, expired, due):
            _seed_unclaimed_job(db_session, case)
        db_session.get(Ticket, bad.ticket_id).execution_block = {"policy": "retry", "not_before": "invalid"}
        blocks = ExecutionBlockRepository(db_session)
        blocks.set_execution_block(delayed.ticket_id, _block(db_session, delayed, delay=300))
        _claim(db_session, expired)
        _expire_lease(db_session, expired)
        block = blocks.set_execution_block(due.ticket_id, _block(db_session, due, "reconcile"))

    with db_session.begin():
        repo = RecoveryRepository(db_session)
        first = repo.discover_candidates(limit=2, after_ticket_id=cursor)
        assert first.candidates == () and first.next_after_ticket_id == delayed.ticket_id
        second = repo.discover_candidates(limit=2, after_ticket_id=first.next_after_ticket_id)
        assert second.candidates == (
            RecoveryCandidate(expired.ticket_id, "expired_attempt", job_attempt_id=expired.attempt_id),
            RecoveryCandidate(due.ticket_id, "reconcile", block_id=block.id),
        )


@pytest.mark.skipif(os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL")
def test_discovery_does_not_lock_or_reserve_the_candidate(postgres_engine):
    case = _new_claim_case()
    with Session(postgres_engine) as writer, writer.begin():
        _seed_unclaimed_job(writer, case)
        _claim(writer, case)
        _expire_lease(writer, case)

    with Session(postgres_engine) as reader, reader.begin():
        reader.execute(text("SET TRANSACTION READ ONLY"))
        candidate = _discover(reader, case)
        assert candidate.job_attempt_id == case.attempt_id
        with Session(postgres_engine) as other, other.begin():
            assert _discover(other, case) == candidate
            assert other.get(Ticket, case.ticket_id, with_for_update={"nowait": True})
            assert other.get(JobAttempt, case.attempt_id, with_for_update={"nowait": True})
