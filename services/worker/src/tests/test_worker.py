"""Queue wakeups and periodic sweeps without database connections or business effects."""
import logging
from contextlib import contextmanager, nullcontext
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest

from backend_core.database import CONNECT_TIMEOUT_SECONDS
from backend_core.repositories.job_discovery import TicketCandidate, TicketDiscoveryPage
from backend_core.repositories.recovery import RecoveryCandidate, RecoveryDiscoveryPage
from backend_core.schemas.queue_message import ApprovalDecided, TicketCreated
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError
from managers.ticket_flow_manager import TicketFlowManager
from services.execution_queue import ExecutionQueue
from services.job_recovery import JobRecoveryService
from services.lease_renewal import LeaseRenewalError
from worker import Worker


def _candidate():
    return TicketCandidate(uuid4(), "initialise")


def _expired():
    return RecoveryCandidate(uuid4(), "expired_attempt", job_attempt_id=uuid4())


def _delivery(message_id):
    ticket = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    return SimpleNamespace(message_id=message_id, message=ticket)


@pytest.fixture
def recovery():
    service = Mock(spec=JobRecoveryService)
    service.discover_candidates.return_value = RecoveryDiscoveryPage((), None)
    service.recover_candidate.return_value = "resolved"
    return service


@pytest.fixture
def queue():
    service = Mock(spec=ExecutionQueue)
    service.read.return_value = []
    service.listen.side_effect = lambda wake, stop: wake.set()
    return service


@pytest.fixture
def polling(recovery, queue):
    config = WorkerConfig(openai_api_key="", poll_interval_seconds=17, poll_batch_size=3)
    manager = Mock(spec=TicketFlowManager)
    manager.discover_tickets.return_value = TicketDiscoveryPage((), None)
    return Worker(manager, config, recovery=lambda: nullcontext(recovery), queue=queue), manager


def test_polls_all_pages_and_dispatches_each_action_by_ticket_id(polling):
    worker, manager = polling
    first = _candidate()
    resumed = TicketCandidate(uuid4(), "execute", expected_state_version=4)
    last = TicketCandidate(uuid4(), "finalise", expected_state_version=6, closure_reason="declined")
    a, b = UUID(int=1), UUID(int=2)
    manager.discover_tickets.side_effect = [
        TicketDiscoveryPage((first,), a), TicketDiscoveryPage((), b),
        TicketDiscoveryPage((resumed, last), None), TicketDiscoveryPage((), None),
    ]
    manager.run_ticket.side_effect = [SimpleNamespace(disposition=d) for d in ("waiting", "no_work", "closed")]
    assert worker.poll_once()
    assert worker.poll_once()
    assert manager.discover_tickets.call_args_list == [
        call(limit=3, after_ticket_id=cursor) for cursor in (None, a, b, None)
    ]
    assert manager.run_ticket.call_args_list == [
        call(c.ticket_id, should_stop=worker._stop.is_set, expected_wait=None) for c in (first, resumed, last)
    ]


def test_nonadvancing_cursor_cannot_spin(polling):
    worker, manager = polling
    manager.discover_tickets.return_value = TicketDiscoveryPage((), uuid4())
    assert not worker.poll_once()
    assert manager.discover_tickets.call_count == 2


@pytest.mark.parametrize("failure", ["commit", "lease", "runtime", "failed", "recovery_required"])
def test_one_problem_does_not_retry_or_starve_another_ticket(polling, failure, caplog):
    worker, manager = polling
    a, b = _candidate(), _candidate()
    token, attempt = uuid4(), uuid4()
    manager.discover_tickets.return_value = TicketDiscoveryPage((a, b), None)
    problem = {
        "commit": JobAttemptCommitError("claim", attempt, token),
        "lease": LeaseRenewalError("private details"),
        "runtime": RuntimeError("private details"),
    }.get(failure, SimpleNamespace(disposition=failure))
    manager.run_ticket.side_effect = [problem, SimpleNamespace(disposition="closed")]
    with caplog.at_level(logging.INFO):
        assert not worker.poll_once()
    assert manager.run_ticket.call_args_list == [
        call(c.ticket_id, should_stop=worker._stop.is_set, expected_wait=None) for c in (a, b)
    ]
    assert str(a.ticket_id) in caplog.text
    assert "private details" not in caplog.text and str(token) not in caplog.text
    if failure == "commit":
        assert str(attempt) in caplog.text


def test_discovery_failure_and_idle_sweep_wait_before_starting_over(polling, monkeypatch, caplog):
    worker, manager = polling
    cursor = uuid4()
    manager.discover_tickets.side_effect = [
        TicketDiscoveryPage((), cursor), RuntimeError("private details"), TicketDiscoveryPage((), None),
    ]
    waits, clock = [], Mock(return_value=0)

    def wait(seconds):
        waits.append(seconds)
        clock.return_value += seconds
        if len(waits) == 3:
            worker.stop()

    monkeypatch.setattr("worker.monotonic", clock)
    monkeypatch.setattr(worker._wake, "wait", wait)
    worker.run()
    assert waits == [CONNECT_TIMEOUT_SECONDS, 17, 17]
    assert manager.discover_tickets.call_args_list == [
        call(limit=3, after_ticket_id=value) for value in (None, cursor, None)
    ]
    manager.run_ticket.assert_not_called()
    assert "Ticket discovery failed" in caplog.text and "private details" not in caplog.text


def test_stop_wakes_idle_loop(polling):
    worker, manager = polling
    discovered = Event()

    def empty(**kwargs):
        discovered.set()
        return TicketDiscoveryPage((), None)

    manager.discover_tickets.side_effect = empty
    thread = Thread(target=worker.run, daemon=True)
    thread.start()
    try:
        assert discovered.wait(3)
    finally:
        worker.stop()
        thread.join(3)
    assert not thread.is_alive()
    manager.discover_tickets.assert_called_once()
    manager.run_ticket.assert_not_called()


def test_wakeup_checks_only_the_queue_and_does_not_postpone_recovery(polling, recovery, queue, monkeypatch):
    worker, manager = polling
    message = ApprovalDecided(
        schema_version=1, message_type="approval_decided", ticket_id=uuid4(), approval_id=uuid4(),
    )
    delivery = SimpleNamespace(message=message, message_id=1)
    queue.read.side_effect = [[], [delivery], [], []]
    manager.run_ticket.return_value = SimpleNamespace(disposition="waiting")
    clock = Mock(return_value=0)
    waits = []

    def wake(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            clock.return_value += 3  # One notification, three seconds after the first sweep.
        elif len(waits) == 3:
            clock.return_value += seconds
        elif len(waits) == 4:
            worker.stop()

    monkeypatch.setattr("worker.monotonic", clock)
    monkeypatch.setattr(worker._wake, "wait", wake)
    worker.run()
    assert waits == [CONNECT_TIMEOUT_SECONDS, 17, 14, 17]
    assert recovery.discover_candidates.call_count == manager.discover_tickets.call_count == 2
    manager.run_ticket.assert_called_once_with(
        message.ticket_id, expected_wait=("approval", message.approval_id), should_stop=worker._stop.is_set,
    )
    queue.acknowledge.assert_called_once_with(delivery)


def test_queue_error_preserves_fallback_sweep(polling, queue, caplog):
    worker, manager = polling
    queue.read.side_effect = RuntimeError("private queue details")
    assert not worker.poll_once()
    manager.discover_tickets.assert_called_once()
    assert "queue read failed" in caplog.text and "private queue details" not in caplog.text


def test_busy_queue_yields_after_a_batch_and_requests_another_read(polling, queue, monkeypatch):
    worker, manager = polling
    deliveries = [_delivery(1), _delivery(2)]
    queue.read.side_effect = [deliveries, []]
    manager.run_ticket.return_value = SimpleNamespace(disposition="closed")
    monkeypatch.setattr("worker.monotonic", Mock(side_effect=[0, 18]))
    assert worker.poll_once()
    queue.read.assert_called_once()
    assert queue.acknowledge.call_args_list == [call(delivery) for delivery in deliveries]
    manager.discover_tickets.assert_called_once()
    assert worker._wake.is_set()


def test_bad_delivery_or_failed_execution_does_not_block_later_messages(polling, queue, caplog):
    worker, manager = polling
    invalid = SimpleNamespace(message_id=1, message=None)
    failed, uncertain, stale = _delivery(2), _delivery(3), _delivery(4)
    queue.read.side_effect = [[invalid, failed], [uncertain, stale], []]
    manager.run_ticket.side_effect = [
        RuntimeError("private details"), SimpleNamespace(disposition="recovery_required"),
        SimpleNamespace(disposition="no_work"),
    ]
    assert not worker.poll_once()
    assert queue.acknowledge.call_args_list == [call(invalid), call(stale)]
    assert "private details" not in caplog.text


def test_shutdown_leaves_unstarted_deliveries_for_redelivery(polling, queue):
    worker, manager = polling
    deliveries = [_delivery(1), _delivery(2)]
    queue.read.return_value = deliveries
    manager.run_ticket.return_value = SimpleNamespace(disposition="closed")
    queue.acknowledge.side_effect = lambda delivery: worker.stop()
    assert worker.poll_once()
    queue.acknowledge.assert_called_once_with(deliveries[0])
    manager.run_ticket.assert_called_once()
    manager.discover_tickets.assert_not_called()


@pytest.mark.parametrize("when", ["before", "discovery", "job"])
def test_shutdown_stops_new_claims_and_pages(polling, when):
    worker, manager = polling
    first, second = _candidate(), _candidate()

    def discover(**kwargs):
        if when == "discovery":
            worker.stop()
        return TicketDiscoveryPage((first, second), uuid4())

    def run(ticket_id, *, should_stop, expected_wait):
        assert not should_stop()
        worker.stop()
        assert should_stop()
        return SimpleNamespace(disposition="no_work")

    manager.discover_tickets.side_effect = discover
    manager.run_ticket.side_effect = run
    if when == "before":
        worker.stop()
    worker.run()
    assert manager.discover_tickets.call_count == int(when != "before")
    expected = [call(first.ticket_id, should_stop=worker._stop.is_set, expected_wait=None)] if when == "job" else []
    assert manager.run_ticket.call_args_list == expected


def test_process_interrupt_is_not_a_candidate_failure(polling):
    worker, manager = polling
    manager.discover_tickets.return_value = TicketDiscoveryPage((_candidate(), _candidate()), None)
    manager.run_ticket.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        worker.poll_once()
    manager.run_ticket.assert_called_once()


def test_recovery_finishes_every_page_before_normal_discovery(polling, recovery):
    worker, manager = polling
    first, retry = _expired(), RecoveryCandidate(uuid4(), "retry", block_id=uuid4())
    a, b = UUID(int=1), UUID(int=2)
    recovery.discover_candidates.side_effect = [
        RecoveryDiscoveryPage((first,), a), RecoveryDiscoveryPage((), b),
        RecoveryDiscoveryPage((retry,), None), RecoveryDiscoveryPage((), None),
    ]
    events = Mock()
    events.attach_mock(recovery.recover_candidate, "recover")
    events.attach_mock(manager.discover_tickets, "discover")
    assert worker.poll_once()
    assert worker.poll_once()
    assert recovery.discover_candidates.call_args_list == [
        call(limit=3, after_ticket_id=cursor) for cursor in (None, a, b, None)
    ]
    assert events.mock_calls == [
        call.recover(first), call.recover(retry),
        call.discover(limit=3, after_ticket_id=None), call.discover(limit=3, after_ticket_id=None),
    ]
    manager.run_ticket.assert_not_called()


@pytest.mark.parametrize("problem", ["cursor", "discovery", "candidate", "manual", "reconcile"])
def test_recovery_problem_does_not_starve_normal_work(polling, recovery, problem, caplog):
    worker, manager = polling
    a, b = _expired(), _expired()
    if problem == "cursor":
        recovery.discover_candidates.return_value = RecoveryDiscoveryPage((), uuid4())
    elif problem == "discovery":
        recovery.discover_candidates.side_effect = RuntimeError("private details")
    else:
        recovery.discover_candidates.return_value = RecoveryDiscoveryPage((a, b), None)
        recovery.recover_candidate.side_effect = [
            RuntimeError("private details") if problem == "candidate" else problem, "resolved",
        ]
    normal = _candidate()
    manager.discover_tickets.return_value = TicketDiscoveryPage((normal,), None)
    manager.run_ticket.return_value = SimpleNamespace(disposition="closed")
    assert not worker.poll_once()
    manager.run_ticket.assert_called_once_with(normal.ticket_id, should_stop=worker._stop.is_set, expected_wait=None)
    if problem == "cursor":
        assert recovery.discover_candidates.call_count == 2
    elif problem != "discovery":
        assert recovery.recover_candidate.call_args_list == [call(a), call(b)]
    assert "private details" not in caplog.text


def test_unconfirmed_recovery_commit_is_not_reported_as_success(recovery, queue, caplog):
    first, other = _expired(), _expired()
    recovery.discover_candidates.return_value = RecoveryDiscoveryPage((first, other), None)
    manager = Mock(spec=TicketFlowManager)
    manager.discover_tickets.return_value = TicketDiscoveryPage((), None)
    transactions = []

    @contextmanager
    def transaction():
        transactions.append(object())
        yield recovery
        if len(transactions) == 2:
            raise RuntimeError("private commit details")

    worker = Worker(manager, WorkerConfig(openai_api_key=""), recovery=transaction, queue=queue)
    with caplog.at_level(logging.INFO):
        assert not worker.poll_once()
    assert len(transactions) == 3
    assert recovery.recover_candidate.call_args_list == [call(first), call(other)]
    assert f"Ticket {first.ticket_id} recovery failed" in caplog.text
    assert f"Ticket {first.ticket_id} recovery resolved" not in caplog.text
    assert "private commit details" not in caplog.text


def test_stop_during_recovery_finishes_one_repair_and_stops_before_claims(polling, recovery):
    worker, manager = polling
    a, b = _expired(), _expired()
    recovery.discover_candidates.return_value = RecoveryDiscoveryPage((a, b), uuid4())

    def stop_after_one(candidate):
        worker.stop()
        return "resolved"

    recovery.recover_candidate.side_effect = stop_after_one
    assert worker.poll_once()
    recovery.discover_candidates.assert_called_once()
    recovery.recover_candidate.assert_called_once_with(a)
    manager.discover_tickets.assert_not_called()
