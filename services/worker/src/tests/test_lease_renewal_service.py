"""Test real heartbeat threads with injected database transaction doubles."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.repositories.job_attempt import ClaimedJobAttempt
from backend_core.schemas.state import StateData
from handlers.registry import HandlerRegistry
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


# Stage 9A: same heartbeat lifecycle, but reconciliation is routed exclusively
# to the service's full locked ownership verification and renewal operation.


@pytest.fixture
def reconciliation_heartbeat_case(renewal_case, monkeypatch):
    case = renewal_case
    data = case.claim.state_data.model_dump(mode="json")
    source_run_id = uuid4()
    data["jobs"][0]["steps"][0].update(status="running", step_run_id=str(source_run_id))
    case.claim = replace(case.claim, purpose="reconciliation", attempt_no=2,
                         state_data=StateData.model_validate(data))
    case.registry = HandlerRegistry()
    case.route = Mock(side_effect=AssertionError("The test service must not invoke routing"))
    case.probe_renew = Mock(return_value=case.now + timedelta(seconds=60))
    case.recovery_service = Mock(return_value=SimpleNamespace(renew_reconciliation_lease=case.probe_renew))
    monkeypatch.setattr(module, "JobRecoveryService", case.recovery_service)
    case.reconciliation_kwargs = dict(action_id=uuid4(), execution_block_id=uuid4(), step_run_id=uuid4(),
                                      determine_eligible_step=case.route, handler_registry=case.registry)

    def create_probe(**kwargs):
        return case.create(**{**case.reconciliation_kwargs, **kwargs})

    case.create_probe = create_probe
    return case


def test_probe_heartbeat_dispatches_with_exact_target_scope(reconciliation_heartbeat_case):
    case = reconciliation_heartbeat_case
    service = case.create_probe()
    old_state = case.claim.state_data.model_dump(mode="json")

    def check_not_yet_confirmed():
        assert service.last_confirmed_expiry is None
        with pytest.raises(LeaseRenewalError, match="not active and confirmed"):
            service.assert_healthy()

    case.commit_hook.side_effect = check_not_yet_confirmed
    case.close_hook.side_effect = check_not_yet_confirmed
    service.start()
    service.assert_healthy()
    assert service.failure is None
    assert service.last_confirmed_expiry == case.probe_renew.return_value
    assert case.events == ["session_open", "begin", "commit", "session_close"]
    assert case.threads[0] != get_ident()
    case.recovery_service.assert_called_once_with(case.sessions[0], case.route, handler_registry=case.registry)
    case.probe_renew.assert_called_once_with(
        ticket_id=case.claim.state_data.ticket.id, job_id=case.claim.job_id,
        job_attempt_id=case.claim.job_attempt_id, lease_token=case.claim.lease_token,
        action_id=case.reconciliation_kwargs["action_id"],
        execution_block_id=case.reconciliation_kwargs["execution_block_id"],
        step_run_id=case.reconciliation_kwargs["step_run_id"],
        expected_state_version=case.claim.state_version, lease_duration_seconds=60,
    )
    assert case.probe_renew.call_args.kwargs["step_run_id"] != case.claim.state_data.jobs[0].steps[0].step_run_id
    assert case.claim.state_data.model_dump(mode="json") == old_state
    case.repository.assert_not_called()
    case.renew.assert_not_called()
    case.route.assert_not_called()


@pytest.mark.parametrize("field", ["action_id", "execution_block_id", "step_run_id"])
@pytest.mark.parametrize("value", [None, "not-a-uuid"])
def test_probe_heartbeat_requires_explicit_uuid_scope(reconciliation_heartbeat_case, field, value):
    case = reconciliation_heartbeat_case
    with pytest.raises(TypeError, match=field):
        case.create_probe(**{field: value})
    case.factory.assert_not_called()


@pytest.mark.parametrize("field,value,message", [
    ("determine_eligible_step", None, "determine_eligible_step"),
    ("determine_eligible_step", "not callable", "determine_eligible_step"),
    ("handler_registry", None, "HandlerRegistry"),
    ("handler_registry", {}, "HandlerRegistry"),
])
def test_probe_heartbeat_requires_routing_and_registry(reconciliation_heartbeat_case, field, value, message):
    case = reconciliation_heartbeat_case
    with pytest.raises(TypeError, match=message):
        case.create_probe(**{field: value})
    case.factory.assert_not_called()


@pytest.mark.parametrize("field", ["action_id", "execution_block_id", "step_run_id", "determine_eligible_step", "handler_registry"])
def test_normal_heartbeat_cannot_accept_probe_scope(renewal_case, field):
    case = renewal_case
    values = {"action_id": uuid4(), "execution_block_id": uuid4(), "step_run_id": uuid4(),
              "determine_eligible_step": Mock(), "handler_registry": HandlerRegistry()}
    with pytest.raises(ValueError, match="not allowed for normal execution"):
        case.create(**{field: values[field]})
    case.factory.assert_not_called()


def test_heartbeat_rejects_unknown_purpose(renewal_case):
    case = renewal_case
    case.claim = replace(case.claim, purpose="unknown")
    with pytest.raises(ValueError, match="Unsupported JobAttempt purpose"):
        case.create()
    case.factory.assert_not_called()


def test_probe_periodic_renewal_reuses_scope_but_not_session(reconciliation_heartbeat_case):
    case = reconciliation_heartbeat_case
    second_committed = Event()

    def committed():
        if case.commit_hook.call_count >= 2:
            second_committed.set()

    case.commit_hook.side_effect = committed
    service = case.create_probe(lease_duration_seconds=10, renewal_interval_seconds=1,
                                database_timeout_seconds=1)
    service.start()
    assert second_committed.wait(4), "Periodic probe renewal did not run"
    service.stop()
    assert service.failure is None
    assert len(case.sessions) >= 2
    assert len(set(map(id, case.sessions))) == len(case.sessions)
    assert set(case.threads) == {case.threads[0]}
    assert case.probe_renew.call_count == len(case.sessions) == case.recovery_service.call_count
    assert case.events == ["session_open", "begin", "commit", "session_close"] * len(case.sessions)
    for call, session in zip(case.recovery_service.call_args_list, case.sessions):
        assert call.args == (session, case.route)
        assert call.kwargs == {"handler_registry": case.registry}
    assert all(call.kwargs == case.probe_renew.call_args_list[0].kwargs for call in case.probe_renew.call_args_list)
    assert case.probe_renew.call_args.kwargs["lease_duration_seconds"] == 10
    case.repository.assert_not_called()


@pytest.mark.parametrize("stage", ["ownership", "commit", "close"])
def test_probe_heartbeat_fails_closed_on_unconfirmed_renewal(reconciliation_heartbeat_case, stage):
    case = reconciliation_heartbeat_case
    target = {"ownership": case.probe_renew, "commit": case.commit_hook, "close": case.close_hook}[stage]
    target.side_effect = ValueError("Sensitive operation details")
    service = case.create_probe()
    with pytest.raises(LeaseRenewalError, match="could not be confirmed"):
        service.start()
    assert service.wait_for_failure(0)
    assert service.last_confirmed_expiry is None
    assert "ValueError" in service.failure and "Sensitive" not in service.failure
    with pytest.raises(LeaseRenewalError):
        service.assert_healthy()
    service.stop()
    assert case.events == (["session_open", "begin", "commit", "session_close"] if stage == "close" else
                           ["session_open", "begin", "rollback", "session_close"])
    case.probe_renew.assert_called_once()
    case.repository.assert_not_called()


def test_probe_heartbeat_stops_on_later_block_or_ownership_change(reconciliation_heartbeat_case):
    case = reconciliation_heartbeat_case
    case.probe_renew.side_effect = [case.probe_renew.return_value, ValueError("Execution block has changed")]
    service = case.create_probe(lease_duration_seconds=10, renewal_interval_seconds=1,
                                database_timeout_seconds=1)
    service.start()
    previous = service.last_confirmed_expiry
    assert service.wait_for_failure(4)
    with pytest.raises(LeaseRenewalError):
        service.assert_healthy()
    service.stop()
    assert service.last_confirmed_expiry == previous
    assert case.probe_renew.call_count == 2
    case.repository.assert_not_called()
