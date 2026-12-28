"""Test real heartbeat threads with injected database transaction doubles."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.repositories.job_attempt import ClaimedJobAttempt
from backend_core.schemas.state import StateData
from services import lease_renewal as module
from services.lease_renewal import LeaseRenewalError, LeaseRenewalService


@pytest.fixture
def renewal_case(monkeypatch):
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    ticket_id, job_id, attempt_id, token = (uuid4() for _ in range(4))
    state = StateData.model_validate({
        "ticket": {"id": str(ticket_id), "type": "booking", "status": "in_progress"},
        "jobs": [{"id": str(job_id), "workflow_id": str(uuid4()), "status": "running",
                  "steps": [{"key": "validate_request", "status": "idle"}]}],
        "outputs": {},
    })
    claim = ClaimedJobAttempt(
        job_attempt_id=attempt_id, job_id=job_id, attempt_no=1,
        lease_token=token, lease_expires_at=now + timedelta(seconds=60),
        state_version=2, state_data=state,
    )
    case = SimpleNamespace(
        now=now, claim=claim, sessions=[], events=[], threads=[], services=[],
        commit_hook=Mock(), close_hook=Mock(), configure=Mock(),
    )
    case.renew = Mock(return_value=now + timedelta(seconds=60))
    case.repository = Mock(return_value=SimpleNamespace(renew_lease=case.renew))
    monkeypatch.setattr(module, "JobAttemptRepository", case.repository)

    def new_session():
        session = MagicMock(spec=Session)
        case.sessions.append(session)
        case.threads.append(get_ident())
        case.events.append("session_open")
        session.__enter__.return_value = session
        session.execute.side_effect = case.configure

        @contextmanager
        def transaction():
            case.events.append("begin")
            try:
                yield
                case.commit_hook()
            except BaseException:
                case.events.append("rollback")
                raise
            else:
                case.events.append("commit")

        def close(*args):
            case.events.append("session_close")
            case.close_hook()
            return False

        session.begin.side_effect = transaction
        session.__exit__.side_effect = close
        return session

    case.factory = Mock(side_effect=new_session)

    def create(**kwargs):
        service = LeaseRenewalService(case.factory, case.claim, **kwargs)
        case.services.append(service)
        return service

    case.create = create
    yield case
    for service in reversed(case.services):
        service.stop()


def test_start_confirms_renewal_only_after_commit_and_close(renewal_case):
    case = renewal_case
    service = case.create()
    state_before = case.claim.state_data.model_dump(mode="json")

    def check_not_yet_confirmed():
        assert service.last_confirmed_expiry is None
        with pytest.raises(LeaseRenewalError, match="not active and confirmed"):
            service.assert_healthy()

    case.commit_hook.side_effect = check_not_yet_confirmed
    case.close_hook.side_effect = check_not_yet_confirmed
    service.start()
    service.assert_healthy()
    assert service.failure is None
    assert service.last_confirmed_expiry == case.renew.return_value
    assert case.events == ["session_open", "begin", "commit", "session_close"]
    assert case.threads[0] != get_ident()
    case.factory.assert_called_once_with()
    case.repository.assert_called_once_with(case.sessions[0])
    case.renew.assert_called_once_with(
        ticket_id=case.claim.state_data.ticket.id,
        job_id=case.claim.job_id,
        job_attempt_id=case.claim.job_attempt_id,
        lease_token=case.claim.lease_token,
        lease_duration_seconds=60,
    )
    case.sessions[0].begin.assert_called_once_with()
    assert case.claim.state_data.model_dump(mode="json") == state_before
    assert case.claim.state_version == 2
    assert not service.wait_for_failure(0)


def test_each_transaction_uses_local_database_timeouts(renewal_case):
    case = renewal_case
    service = case.create(database_timeout_seconds=3)
    service.start()
    query, parameters = case.configure.call_args.args
    sql = str(query)
    assert "set_config('lock_timeout', :timeout, true)" in sql
    assert "set_config('statement_timeout', :timeout, true)" in sql
    assert parameters == {"timeout": "3000ms"}
    case.configure.assert_called_once()


@pytest.mark.parametrize("field", ["lease_duration_seconds", "renewal_interval_seconds",
                                   "database_timeout_seconds", "lifecycle_timeout_seconds"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "15", None])
def test_invalid_timing_configuration(renewal_case, field, value):
    with pytest.raises(ValueError, match=field):
        renewal_case.create(**{field: value})
    renewal_case.factory.assert_not_called()


@pytest.mark.parametrize("interval,timeout,duration", [(15, 5, 20), (15, 5, 19), (60, 1, 60)])
def test_requires_renewal_margin(renewal_case, interval, timeout, duration):
    with pytest.raises(ValueError, match="Lease duration must exceed"):
        renewal_case.create(lease_duration_seconds=duration, renewal_interval_seconds=interval,
                            database_timeout_seconds=timeout)
    renewal_case.factory.assert_not_called()


def test_health_before_start_and_stop_before_start(renewal_case):
    service = renewal_case.create()
    with pytest.raises(LeaseRenewalError, match="not active and confirmed"):
        service.assert_healthy()
    service.stop()
    service.stop()
    assert service.failure is None
    assert service.last_confirmed_expiry is None
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        service.start()
    renewal_case.factory.assert_not_called()


def test_start_is_single_use_and_stop_is_idempotent(renewal_case):
    case = renewal_case
    service = case.create()
    service.start()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        service.start()
    service.stop()
    service.stop()
    assert service.failure is None
    assert not service.wait_for_failure(0)
    with pytest.raises(LeaseRenewalError, match="not active and confirmed"):
        service.assert_healthy()
    with pytest.raises(RuntimeError, match="cannot be restarted"):
        service.start()
    case.factory.assert_called_once_with()


def test_periodic_renewals_use_fresh_sessions_and_one_thread(renewal_case):
    case = renewal_case
    second_committed = Event()

    def committed():
        if case.commit_hook.call_count == 2:
            second_committed.set()

    case.commit_hook.side_effect = committed
    service = case.create(lease_duration_seconds=10, renewal_interval_seconds=1,
                          database_timeout_seconds=1)
    service.start()
    assert second_committed.wait(4), "Periodic renewal did not run"
    service.stop()
    assert service.failure is None
    assert len(case.sessions) >= 2
    assert len(set(map(id, case.sessions))) == len(case.sessions)
    assert set(case.threads) == {case.threads[0]}
    assert case.threads[0] != get_ident()
    assert case.renew.call_count == len(case.sessions)
    assert case.events == ["session_open", "begin", "commit", "session_close"] * len(case.sessions)
    for session in case.sessions:
        session.begin.assert_called_once_with()
        session.__exit__.assert_called_once()
    assert all(call.kwargs["lease_duration_seconds"] == 10 for call in case.renew.call_args_list)
    assert all(call.kwargs["lease_token"] == case.claim.lease_token for call in case.renew.call_args_list)


@pytest.mark.parametrize("stage", ["factory", "configure", "repository", "commit", "close"])
def test_initial_failure_is_fail_closed_and_not_reported_as_success(renewal_case, stage):
    case = renewal_case
    target = {"factory": case.factory, "configure": case.configure, "repository": case.renew,
              "commit": case.commit_hook, "close": case.close_hook}[stage]
    target.side_effect = RuntimeError("sensitive SQL parameters must not be published")
    service = case.create()
    with pytest.raises(LeaseRenewalError, match="could not be confirmed"):
        service.start()
    assert service.wait_for_failure(0)
    assert "RuntimeError" in service.failure
    assert "sensitive" not in service.failure
    assert service.last_confirmed_expiry is None
    with pytest.raises(LeaseRenewalError, match="could not be confirmed"):
        service.assert_healthy()
    service.stop()
    case.factory.assert_called_once_with()
    if stage in ("configure", "repository", "commit"):
        assert case.events == ["session_open", "begin", "rollback", "session_close"]
    elif stage == "close":
        assert case.events == ["session_open", "begin", "commit", "session_close"]
    else:
        assert case.events == []


@pytest.mark.parametrize("error_type", [ValueError, LookupError])
def test_repository_ownership_rejection_stops_future_renewals(renewal_case, error_type):
    case = renewal_case
    case.renew.side_effect = error_type("Rejected ownership")
    service = case.create()
    with pytest.raises(LeaseRenewalError):
        service.start()
    assert service.wait_for_failure(0)
    service.stop()
    assert error_type.__name__ in service.failure
    case.renew.assert_called_once()
    assert case.events == ["session_open", "begin", "rollback", "session_close"]


def test_failure_after_initial_success_signals_coordinator(renewal_case):
    case = renewal_case
    case.renew.side_effect = [case.renew.return_value, ValueError("Invalid lease token")]
    service = case.create(lease_duration_seconds=10, renewal_interval_seconds=1,
                          database_timeout_seconds=1)
    service.start()
    original_expiry = service.last_confirmed_expiry
    assert service.wait_for_failure(4)
    with pytest.raises(LeaseRenewalError, match="could not be confirmed"):
        service.assert_healthy()
    service.stop()
    assert service.last_confirmed_expiry == original_expiry
    assert case.renew.call_count == 2
    assert case.events == ["session_open", "begin", "commit", "session_close",
                           "session_open", "begin", "rollback", "session_close"]


def test_monotonic_safety_window_expires_even_without_thread_response(renewal_case, monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(module, "monotonic", clock)
    service = renewal_case.create()
    service.start()
    clock.return_value = 159.999
    service.assert_healthy()
    clock.return_value = 160.0
    with pytest.raises(LeaseRenewalError, match="safety window has elapsed"):
        service.assert_healthy()
    assert service.wait_for_failure(0)
    service.stop()
    renewal_case.renew.assert_called_once()


def test_initial_commit_after_safety_window_is_rejected(renewal_case, monkeypatch):
    case = renewal_case
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(module, "monotonic", clock)

    def late_commit():
        clock.return_value = 160.0

    case.commit_hook.side_effect = late_commit
    service = case.create()
    with pytest.raises(LeaseRenewalError, match="exceeded its safety window"):
        service.start()
    assert service.wait_for_failure(0)
    assert service.last_confirmed_expiry is None
    service.stop()
    case.renew.assert_called_once()


def test_startup_timeout_cannot_be_reversed_by_a_late_commit(renewal_case):
    case = renewal_case
    entered = Event()
    release = Event()

    def delayed_commit():
        entered.set()
        assert release.wait(6)

    case.commit_hook.side_effect = delayed_commit
    service = case.create(lifecycle_timeout_seconds=1)
    try:
        with pytest.raises(LeaseRenewalError, match="Initial lease renewal timed out"):
            service.start()
        assert entered.is_set()
        assert service.wait_for_failure(0)
        assert service.last_confirmed_expiry is None
    finally:
        release.set()
        service.stop()
    assert service.failure == "Initial lease renewal timed out"
    assert service.last_confirmed_expiry is None
    assert case.events == ["session_open", "begin", "commit", "session_close"]
    case.renew.assert_called_once()


def test_shutdown_timeout_is_failure_and_late_renewal_cannot_revive_it(renewal_case):
    case = renewal_case
    entered = Event()
    release = Event()

    def renew(**kwargs):
        if case.renew.call_count == 2:
            entered.set()
            assert release.wait(6)
        return case.now + timedelta(seconds=60 + case.renew.call_count)

    case.renew.side_effect = renew
    service = case.create(lease_duration_seconds=10, renewal_interval_seconds=1,
                          database_timeout_seconds=1, lifecycle_timeout_seconds=1)
    service.start()
    original_expiry = service.last_confirmed_expiry
    try:
        assert entered.wait(4)
        with pytest.raises(LeaseRenewalError, match="did not stop before timeout"):
            service.stop()
        assert service.wait_for_failure(0)
        with pytest.raises(LeaseRenewalError):
            service.assert_healthy()
    finally:
        release.set()
        service.stop()
    assert service.last_confirmed_expiry == original_expiry
    assert service.failure == "Lease renewal thread did not stop before timeout"
    assert case.renew.call_count == 2


def test_thread_start_failure_is_reported_without_using_database(renewal_case, monkeypatch):
    case = renewal_case
    monkeypatch.setattr(module.Thread, "start", Mock(side_effect=RuntimeError("thread limit")))
    service = case.create()
    with pytest.raises(LeaseRenewalError, match="thread could not start"):
        service.start()
    assert service.wait_for_failure(0)
    assert service.last_confirmed_expiry is None
    case.factory.assert_not_called()
    service.stop()


@pytest.mark.parametrize("stage", ["factory", "configure"])
def test_late_connection_or_timeout_setup_does_not_start_new_renewal(renewal_case, stage):
    case = renewal_case
    entered = Event()
    release = Event()
    target = case.factory if stage == "factory" else case.configure
    original = target.side_effect

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(6)
        return original(*args, **kwargs) if original is not None else None

    target.side_effect = delayed
    service = case.create(lifecycle_timeout_seconds=1)
    try:
        with pytest.raises(LeaseRenewalError, match="Initial lease renewal timed out"):
            service.start()
        assert entered.is_set()
    finally:
        release.set()
        service.stop()
    case.renew.assert_not_called()
    assert service.wait_for_failure(0)
    assert service.last_confirmed_expiry is None
    assert case.events == ["session_open", "begin", "commit", "session_close"]
    if stage == "factory":
        case.configure.assert_not_called()


def test_late_second_commit_cannot_bridge_expired_safety_window(renewal_case, monkeypatch):
    case = renewal_case
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(module, "monotonic", clock)

    def commit():
        if case.commit_hook.call_count == 2:
            # First safety window ends at 110; second renewal began at 101.
            # A successful second commit at 110 cannot restore continuous
            # local confidence even though its own new window ends at 111.
            clock.return_value = 110.0

    case.commit_hook.side_effect = commit
    service = case.create(lease_duration_seconds=10, renewal_interval_seconds=1,
                          database_timeout_seconds=1)
    service.start()
    clock.return_value = 101.0
    assert service.wait_for_failure(4)
    service.stop()
    assert "exceeded its safety window" in service.failure
    assert case.renew.call_count == 2


def test_missing_expiry_is_not_confirmation(renewal_case):
    case = renewal_case
    case.renew.return_value = None
    service = case.create()
    with pytest.raises(LeaseRenewalError, match="did not return a confirmed expiry"):
        service.start()
    assert service.wait_for_failure(0)
    assert service.last_confirmed_expiry is None
    service.stop()
