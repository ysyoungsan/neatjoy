"""TicketFlow routing boundaries. Only JobFlowManager can claim work."""

from dataclasses import replace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from backend_core.repositories.job_discovery import JobCandidate, TicketCandidate
from flows.ticket_flow import TicketFlow
from managers.job_flow_manager import JobAttemptCommitError, JobClaimRejected, JobFlowManager
from schemas import JobResult, TicketResult
from services.lease_renewal import LeaseRenewalError

from .test_job_attempt_integration import _new_claim_case


@pytest.fixture
def route():
    case = _new_claim_case(two_jobs=True)
    manager = Mock(spec=JobFlowManager)
    return case, manager


def _execute(case, version=1, previous=None, response=None):
    job = JobCandidate(
        ticket_id=case.ticket_id, job_id=case.job_id, expected_state_version=version,
        expected_previous_attempt_id=previous, wait_response_id=response,
    )
    return TicketCandidate(case.ticket_id, "execute", version, job=job)


def _result(case, version, status="completed", outcome=None):
    job = next(j for j in case.initial_state.jobs if j.id == case.job_id).model_copy(deep=True)
    job.status = "running" if status == "recovery_required" else status
    job.outcome = outcome
    return JobResult(job=job, status=status, state_version=version)


def test_ticket_result_serialises_disposition_and_rejects_status():
    ticket_id = uuid4()
    result = TicketResult(ticket_id=ticket_id, disposition="no_work")
    assert result.model_dump(exclude_none=True) == {"ticket_id": ticket_id, "disposition": "no_work"}
    with pytest.raises(ValueError, match="status"):
        TicketResult.model_validate({"ticket_id": ticket_id, "status": "no_work"})


def test_rechecks_same_ticket_after_each_job_and_forwards_exact_claim(route):
    case, manager = route
    other = case.next_job()
    first = _execute(case, 4, uuid4(), uuid4())
    second = _execute(other, 9)
    manager.discover_ticket.side_effect = [
        first, second, TicketCandidate(case.ticket_id, "finalise", 14, closure_reason="completed"),
    ]
    manager.run_job.side_effect = [_result(case, 9), _result(other, 14)]
    result = TicketFlow(case.ticket_id, manager).kickoff(inputs={"ticket_id": str(uuid4()), "state_version": 1})
    assert result == TicketResult(
        disposition="finalise", ticket_id=case.ticket_id, state_version=14, closure_reason="completed",
    )
    assert manager.method_calls == [
        call.discover_ticket(case.ticket_id), call.run_job(**first.job),
        call.discover_ticket(case.ticket_id), call.run_job(**second.job),
        call.discover_ticket(case.ticket_id),
    ]


@pytest.mark.parametrize("mismatch", ["type", "id", "initialise", "finalise", "no_wait"])
def test_response_only_resumes_the_matching_wait(route, mismatch):
    case, manager = route
    response = uuid4()
    candidate = replace(_execute(case, response=response), wait_type="approval")
    manager.discover_ticket.return_value = {
        "type": replace(candidate, wait_type="input_request"),
        "id": replace(_execute(case, response=uuid4()), wait_type="approval"),
        "initialise": TicketCandidate(case.ticket_id, "initialise"),
        "finalise": TicketCandidate(case.ticket_id, "finalise", 9, closure_reason="completed"),
        "no_wait": _execute(case),
    }[mismatch]
    result = TicketFlow(case.ticket_id, manager, expected_wait=("approval", response)).kickoff()
    assert result.disposition == "no_work"
    manager.run_job.assert_not_called()


def test_matching_response_does_not_restrict_successor_jobs(route):
    case, manager = route
    response = uuid4()
    other = case.next_job()
    resumed = replace(_execute(case, 4, uuid4(), response), wait_type="input_request")
    successor = _execute(other, 9)
    manager.discover_ticket.side_effect = [resumed, successor]
    manager.run_job.side_effect = [_result(case, 9), _result(other, 14, status="waiting")]
    result = TicketFlow(case.ticket_id, manager, expected_wait=("input_request", response)).kickoff()
    assert result.disposition == "waiting"
    assert manager.run_job.call_args_list == [call(**resumed.job), call(**successor.job)]


@pytest.mark.parametrize("status", ["waiting", "failed", "recovery_required"])
def test_stopping_result_never_selects_another_job(route, status):
    case, manager = route
    manager.discover_ticket.return_value = _execute(case)
    manager.run_job.return_value = _result(case, 4, status)
    assert TicketFlow(case.ticket_id, manager).kickoff() == TicketResult(
        ticket_id=case.ticket_id, disposition=status, state_version=4,
    )
    manager.discover_ticket.assert_called_once_with(case.ticket_id)
    manager.run_job.assert_called_once()


@pytest.mark.parametrize("error", [
    JobAttemptCommitError("finalisation", uuid4(), uuid4()), LeaseRenewalError("lost"), RuntimeError("stopped"),
])
def test_execution_errors_propagate_without_retry_or_closure(route, error):
    case, manager = route
    manager.discover_ticket.return_value = _execute(case)
    manager.run_job.side_effect = error
    with pytest.raises(type(error)):
        TicketFlow(case.ticket_id, manager).kickoff()
    manager.discover_ticket.assert_called_once()
    manager.run_job.assert_called_once()


def test_stale_claim_yields_without_retry(route):
    case, manager = route
    manager.discover_ticket.return_value = _execute(case)
    manager.run_job.side_effect = JobClaimRejected("stale")
    assert TicketFlow(case.ticket_id, manager).kickoff().disposition == "no_work"
    manager.run_job.assert_called_once()
    manager.discover_ticket.assert_called_once()


@pytest.mark.parametrize("fault", ["other_ticket", "other_job_ticket", "different_version", "repeated_job",
                                   "wrong_result", "unknown_outcome", "stale_snapshot", "no_progress"])
def test_invalid_routing_cannot_authorise_another_claim(route, fault):
    case, manager = route
    first = _execute(case)
    next_job = _execute(case.next_job(), 6)
    result = _result(case, 6)
    if fault == "other_ticket":
        next_job = TicketCandidate(uuid4(), "finalise", 6, closure_reason="completed")
    elif fault == "other_job_ticket":
        next_job.job["ticket_id"] = uuid4()
    elif fault == "different_version":
        next_job.job["expected_state_version"] = 1
    elif fault == "repeated_job":
        next_job = _execute(case, 6)
    elif fault == "wrong_result":
        result = _result(case.next_job(), 6)
    elif fault == "stale_snapshot":
        next_job = _execute(case.next_job(), 5)
    elif fault == "no_progress":
        result = _result(case, 1)
    else:
        result = _result(case, 6, outcome="unknown")
    manager.discover_ticket.side_effect = [first, next_job]
    manager.run_job.return_value = result
    with pytest.raises(ValueError):
        TicketFlow(case.ticket_id, manager).kickoff()
    manager.run_job.assert_called_once_with(**first.job)
