"""Opt-in JobAttempt concurrency tests on a disposable PostgreSQL cluster.

NEATJOY_RUN_CONCURRENCY_TESTS=1 permits real commits from independent
neatjoy_app sessions. The session fixture discards the entire cluster.
"""
import os
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.state import StateData

if __package__:
    from .test_job_attempt_integration import (
        _new_claim_case, _seed_unclaimed_job, _claim, _renew, _end,
        _finish_steps, _expire_lease, _start_arguments, _manual_block,
        _read_execution_rows,
    )
    from .test_step_run_concurrency import (
        _configure_transaction, _assert_lock_not_available,
    )
else:
    from test_job_attempt_integration import (
        _new_claim_case, _seed_unclaimed_job, _claim, _renew, _end,
        _finish_steps, _expire_lease, _start_arguments, _manual_block,
        _read_execution_rows,
    )
    from test_step_run_concurrency import (
        _configure_transaction, _assert_lock_not_available,
    )


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Committed local test data requires explicit opt-in",
)


@pytest.fixture
def committed_unclaimed_jobs(postgres_engine):
    cases = (_new_claim_case(), _new_claim_case())
    with Session(postgres_engine) as session, session.begin():
        _configure_transaction(session)
        for case in cases:
            _seed_unclaimed_job(session, case)
    return cases


def _assert_saved_claim(session, case, owner=None):
    rows = _read_execution_rows(session, case.ticket_id)
    assert len(rows["states"]) == (1 if owner is None else 2)
    assert rows["states"][0]["id"] == case.state_id
    assert StateData.model_validate(rows["states"][0]["data"]) == case.initial_state
    state = rows["states"][-1]
    progress = StateData.model_validate(state["data"])
    assert rows["step_runs"] == rows["job_outputs"] == []
    if owner is None:
        assert rows["job_attempts"] == []
        assert state["version"] == 1 and progress == case.initial_state
    else:
        attempt, = rows["job_attempts"]
        assert attempt["id"] == owner.attempt_id and attempt["lease_token"] == owner.lease_token
        assert attempt["attempt_no"] == 1
        assert attempt["status"] == "running" and attempt["ended_at"] is None
        expected = case.initial_state.model_dump(mode="json")
        expected["jobs"][0]["status"] = "running"
        assert state["version"] == 2 and progress == StateData.model_validate(expected)


def _assert_conflict(session, action):
    with pytest.raises(DBAPIError) as blocked:
        with session.begin():
            _configure_transaction(session)
            action()
    _assert_lock_not_available(blocked.value)


@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_competing_claims_postgresql(postgres_engine, committed_unclaimed_jobs, release):
    case, unrelated = committed_unclaimed_jobs
    contender = replace(case, attempt_id=uuid4(), lease_token=uuid4())
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        transaction = a.begin()
        try:
            _configure_transaction(a)
            pid = a.scalar(select(func.pg_backend_pid()))
            assert _claim(a, case).state_version == 2
            with b.begin():
                _configure_transaction(b)
                assert b.scalar(select(func.pg_backend_pid())) != pid
                _assert_saved_claim(b, case)  # Uncommitted claim is invisible.
            _assert_conflict(b, lambda: _claim(b, contender))
            # A Ticket-local lock must not block unrelated first claims.
            with b.begin():
                _configure_transaction(b)
                assert _claim(b, unrelated).state_version == 2
            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()
        if release == "commit":
            for version, message in ((1, "State version mismatch"), (2, "Job is not idle")):
                with pytest.raises(ValueError, match=message):
                    with b.begin():
                        _configure_transaction(b)
                        _claim(b, contender, version)
            winner = case
        else:
            with b.begin():
                _configure_transaction(b)
                _assert_saved_claim(b, case)
                _claim(b, contender)
            winner = contender
        with b.begin():
            _configure_transaction(b)
            _assert_saved_claim(b, case, winner)
            _assert_saved_claim(b, unrelated, unrelated)


def test_block_creation_serialises_claim_postgresql(postgres_engine, committed_unclaimed_jobs):
    case, _ = committed_unclaimed_jobs
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            block = ExecutionBlockRepository(a).set_execution_block(case.ticket_id, _manual_block(a))
            _assert_conflict(b, lambda: _claim(b, case))
        with pytest.raises(ValueError, match="Ticket execution is blocked"):
            with b.begin():
                _configure_transaction(b)
                _claim(b, case)
        with b.begin():
            _configure_transaction(b)
            _assert_saved_claim(b, case)
            assert ExecutionBlockRepository(b).get_execution_block(case.ticket_id) == block


def test_renewal_locks_ticket_and_attempt_not_state_postgresql(postgres_engine, committed_unclaimed_jobs):
    case, _ = committed_unclaimed_jobs
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            claimed = _claim(a, case)
        with a.begin():
            _configure_transaction(a)
            renewed = _renew(a, case)
            assert renewed > claimed.lease_expires_at
            with b.begin():
                _configure_transaction(b)
                # Readers can still see both committed snapshots during renewal.
                assert b.scalar(select(JobAttempt.lease_expires_at).where(
                    JobAttempt.id == case.attempt_id)) == claimed.lease_expires_at
                _assert_saved_claim(b, case, case)
            _assert_conflict(b, lambda: b.scalar(select(JobAttempt.id).where(
                JobAttempt.id == case.attempt_id).with_for_update(nowait=True)))
            _assert_conflict(b, lambda: b.scalar(select(Ticket.id).where(
                Ticket.id == case.ticket_id).with_for_update(nowait=True)))
            _assert_conflict(b, lambda: StepRunRepository(b).start_step_run(
                **_start_arguments(case, claimed.state_version)))
        with b.begin():
            _configure_transaction(b)
            assert b.scalar(select(JobAttempt.lease_expires_at).where(
                JobAttempt.id == case.attempt_id)) == renewed
            _assert_saved_claim(b, case, case)
            started = StepRunRepository(b).start_step_run(**_start_arguments(case, 2))
            assert started.state_version == 3
        with b.begin():
            _configure_transaction(b)
            rows = _read_execution_rows(b, case.ticket_id)
            assert rows["step_runs"][0]["id"] == started.step_run_id
            assert rows["job_attempts"][0]["lease_expires_at"] == renewed


@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_block_serialises_renewal_postgresql(postgres_engine, committed_unclaimed_jobs, release):
    case, _ = committed_unclaimed_jobs
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            claimed = _claim(a, case)
        transaction = a.begin()
        try:
            _configure_transaction(a)
            ExecutionBlockRepository(a).set_execution_block(case.ticket_id, _manual_block(a))
            _assert_conflict(b, lambda: _renew(b, case))
            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()
        if release == "commit":
            with pytest.raises(ValueError, match="Ticket execution is blocked"):
                with b.begin():
                    _configure_transaction(b)
                    _renew(b, case)
            expected_expiry = claimed.lease_expires_at
        else:
            with b.begin():
                _configure_transaction(b)
                expected_expiry = _renew(b, case)
                assert expected_expiry > claimed.lease_expires_at
        with b.begin():
            _configure_transaction(b)
            _assert_saved_claim(b, case, case)
            assert b.scalar(select(JobAttempt.lease_expires_at).where(
                JobAttempt.id == case.attempt_id)) == expected_expiry


def test_renewal_refreshes_cached_expiry_postgresql(postgres_engine, committed_unclaimed_jobs):
    case, _ = committed_unclaimed_jobs
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            claimed = _claim(a, case)
        with pytest.raises(ValueError, match="Execution lease has expired"):
            with b.begin():
                _configure_transaction(b)
                cached = b.get(JobAttempt, case.attempt_id)
                assert cached.lease_expires_at == claimed.lease_expires_at
                # Another transaction expires the lease while B retains an
                # ORM identity-map entry. The normal renewal must refresh it.
                with a.begin():
                    _configure_transaction(a)
                    _expire_lease(a, case)
                assert cached.lease_expires_at == claimed.lease_expires_at
                _renew(b, case)
        with b.begin():
            _configure_transaction(b)
            now = b.scalar(select(func.clock_timestamp()))
            assert b.scalar(select(JobAttempt.lease_expires_at).where(
                JobAttempt.id == case.attempt_id)) <= now
            _assert_saved_claim(b, case, case)


def test_renewal_does_not_lock_unrelated_attempt_postgresql(postgres_engine, committed_unclaimed_jobs):
    case, unrelated = committed_unclaimed_jobs
    wrong_scope = replace(case, ticket_id=unrelated.ticket_id)
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            _claim(a, case)
        with a.begin():
            _configure_transaction(a)
            _renew(a, case)  # Holds case's Ticket and Attempt row locks.
            # Locking an unrelated Ticket must not then lock the wrong Attempt.
            with pytest.raises(LookupError, match="JobAttempt not found for Ticket and Job"):
                with b.begin():
                    _configure_transaction(b)
                    _renew(b, wrong_scope)
            with b.begin():
                _configure_transaction(b)
                _assert_saved_claim(b, unrelated)


@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_finalise_serialises_renewal_postgresql(postgres_engine, committed_unclaimed_jobs, release):
    case, _ = committed_unclaimed_jobs
    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            claimed = _claim(a, case)
        # A waiting result produces no JobOutput. The actual StepRun and
        # State are persisted through the normal StepRun repository.
        finalised, _ = _finish_steps(a, case, claimed.state_version, "waiting")
        with a.begin():
            _configure_transaction(a)
            before = _read_execution_rows(a, case.ticket_id)
        run_id = before["step_runs"][0]["id"]
        transaction = a.begin()
        try:
            _configure_transaction(a)
            ended = _end(a, case, finalised.state_version)
            assert ended.status == "yielded"
            with b.begin():
                _configure_transaction(b)
                assert _read_execution_rows(b, case.ticket_id) == before
            # Direct lock probes establish that each relevant row is locked,
            # not merely that the competing repository call hits the Ticket.
            for model, row_id in ((Ticket, case.ticket_id), (JobAttempt, case.attempt_id),
                                  (StepRun, run_id)):
                _assert_conflict(b, lambda: b.scalar(select(model.id).where(
                    model.id == row_id).with_for_update(nowait=True)))
            _assert_conflict(b, lambda: _renew(b, case))
            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()
        if release == "commit":
            with pytest.raises(ValueError, match="JobAttempt is not running"):
                with b.begin():
                    _configure_transaction(b)
                    _renew(b, case)
            expected_expiry = claimed.lease_expires_at
        else:
            with b.begin():
                _configure_transaction(b)
                assert _read_execution_rows(b, case.ticket_id) == before
                expected_expiry = _renew(b, case)
                assert expected_expiry > claimed.lease_expires_at
            with b.begin():
                _configure_transaction(b)
                ended = _end(b, case, finalised.state_version)
        with b.begin():
            _configure_transaction(b)
            after = _read_execution_rows(b, case.ticket_id)
            for table in ("tickets", "states", "step_runs", "job_outputs"):
                assert after[table] == before[table]
            attempt, = after["job_attempts"]
            assert attempt["status"] == "yielded" and attempt["ended_at"] == ended.ended_at
            assert attempt["lease_expires_at"] == expected_expiry
            assert attempt["lease_token"] == case.lease_token

@pytest.mark.parametrize("mode", ["wait", "repair"])
def test_competing_resumptions_postgresql(postgres_engine, mode):
    from .test_job_resumption import _custom_case, _input_wait, _next, _repair, _resume

    with Session(postgres_engine) as a, Session(postgres_engine) as b:
        with a.begin():
            _configure_transaction(a)
            case = _custom_case(a, {"type": "input_request"})
            if mode == "wait":
                response, version = _input_wait(a, case), 4
            else:
                _claim(a, case)
                _repair(a, case)
                response, version = None, 2
        winner, contender = _next(case), _next(case)
        with a.begin():
            _configure_transaction(a)
            claim = _resume(a, winner, case.attempt_id, version, response)
            assert claim.attempt_no == 2
            _assert_conflict(b, lambda: _resume(b, contender, case.attempt_id, version, response))
        expected = "State version mismatch" if mode == "wait" else "unfinished JobAttempt"
        with pytest.raises(ValueError, match=expected):
            with b.begin():
                _configure_transaction(b)
                _resume(b, contender, case.attempt_id, version, response)
        with b.begin():
            rows = _read_execution_rows(b, case.ticket_id)
            assert len(rows["states"]) == (5 if mode == "wait" else 2)
            assert len(rows["job_attempts"]) == 2
            assert [r["id"] for r in rows["job_attempts"] if r["status"] == "running"] == [winner.attempt_id]
