"""Polling behaviour without real sleeps, database connections or business effects."""
import logging
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest

from backend_core.repositories.job_discovery import TicketCandidate, TicketDiscoveryPage
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError
from managers.ticket_flow_manager import TicketFlowManager
from services.lease_renewal import LeaseRenewalError
from worker import Worker


def _candidate():
    return TicketCandidate(uuid4(), "initialise")


@pytest.fixture
def polling():
    config = WorkerConfig(openai_api_key="", poll_interval_seconds=17, poll_batch_size=3)
    manager = Mock(spec=TicketFlowManager)
    manager.discover_tickets.return_value = TicketDiscoveryPage((), None)
    return Worker(manager, config), manager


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
        call(c.ticket_id, should_stop=worker._stop.is_set) for c in (first, resumed, last)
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
        call(c.ticket_id, should_stop=worker._stop.is_set) for c in (a, b)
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
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            worker.stop()

    monkeypatch.setattr(worker._stop, "wait", wait)
    worker.run()
    assert waits == [17, 17]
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


@pytest.mark.parametrize("when", ["before", "discovery", "job"])
def test_shutdown_stops_new_claims_and_pages(polling, when):
    worker, manager = polling
    first, second = _candidate(), _candidate()

    def discover(**kwargs):
        if when == "discovery":
            worker.stop()
        return TicketDiscoveryPage((first, second), uuid4())

    def run(ticket_id, *, should_stop):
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
    expected = [call(first.ticket_id, should_stop=worker._stop.is_set)] if when == "job" else []
    assert manager.run_ticket.call_args_list == expected


def test_process_interrupt_is_not_a_candidate_failure(polling):
    worker, manager = polling
    manager.discover_tickets.return_value = TicketDiscoveryPage((_candidate(), _candidate()), None)
    manager.run_ticket.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        worker.poll_once()
    manager.run_ticket.assert_called_once()
