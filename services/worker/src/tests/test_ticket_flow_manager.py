"""Manager transaction boundaries and TicketFlow routing results."""

from unittest.mock import MagicMock, Mock, call
from uuid import uuid4

import pytest

from flows import ticket_flow
from managers import ticket_flow_manager as module
from managers.ticket_flow_manager import TicketFlowManager
from schemas import TicketResult


@pytest.fixture
def lifecycle(monkeypatch):
    jobs = MagicMock()
    flow = Mock()
    repository = Mock()
    monkeypatch.setattr(ticket_flow, "TicketFlow", flow)
    monkeypatch.setattr(module, "TicketRepository", repository)
    return uuid4(), jobs, flow, repository


def test_initialise_then_rediscover_and_commit_the_actual_closed_version(lifecycle):
    ticket, jobs, flow, repository = lifecycle
    initial, final = MagicMock(), MagicMock()
    jobs.session_factory.side_effect = [initial, final]
    repository.return_value.finalise_ticket.return_value.version = 8
    stop = Mock(return_value=False)

    def after_commit():
        initial.__exit__.assert_called_once()
        return TicketResult(ticket_id=ticket, disposition="finalise", state_version=7, closure_reason="completed")

    flow.side_effect = [
        Mock(kickoff=Mock(return_value=TicketResult(ticket_id=ticket, disposition="initialise"))),
        Mock(kickoff=Mock(side_effect=after_commit)),
    ]
    result = TicketFlowManager(jobs).run_ticket(ticket, should_stop=stop)
    assert result == TicketResult(ticket_id=ticket, disposition="closed", state_version=8, closure_reason="completed")
    assert flow.call_args_list == [call(ticket, jobs, should_stop=stop, expected_wait=None)] * 2
    assert repository.call_args_list == [
        call(initial.__enter__.return_value, messaging=jobs.messaging),
        call(final.__enter__.return_value, verify_reconciliation=jobs.verify_reconciliation, messaging=jobs.messaging),
    ]
    repository.return_value.initialise_ticket.assert_called_once_with(ticket)
    repository.return_value.finalise_ticket.assert_called_once_with(
        ticket, expected_state_version=7, closure_reason="completed",
    )
    final.__exit__.assert_called_once()


@pytest.mark.parametrize("disposition", ["no_work", "waiting", "failed", "recovery_required"])
def test_stopping_result_needs_no_ticket_write(lifecycle, disposition):
    ticket, jobs, flow, repository = lifecycle
    result = TicketResult(
        ticket_id=ticket, disposition=disposition, state_version=None if disposition == "no_work" else 4,
    )
    flow.return_value.kickoff.return_value = result
    assert TicketFlowManager(jobs).run_ticket(ticket) == result
    jobs.session_factory.assert_not_called()
    repository.assert_not_called()


@pytest.mark.parametrize("phase", ["initialise", "finalise"])
def test_commit_failure_propagates_without_retry_or_success(lifecycle, phase):
    ticket, jobs, flow, repository = lifecycle
    flow.return_value.kickoff.return_value = (
        TicketResult(ticket_id=ticket, disposition="initialise") if phase == "initialise" else
        TicketResult(ticket_id=ticket, disposition="finalise", state_version=6, closure_reason="declined")
    )
    session = jobs.session_factory.return_value.__enter__.return_value
    session.begin.return_value.__exit__.side_effect = RuntimeError("unconfirmed commit")
    with pytest.raises(RuntimeError, match="unconfirmed commit"):
        TicketFlowManager(jobs).run_ticket(ticket)
    flow.return_value.kickoff.assert_called_once()
    jobs.session_factory.assert_called_once()


@pytest.mark.parametrize("fault", ["other_ticket", "already_closed", "invalid"])
def test_flow_cannot_authorise_another_ticket_or_claim_closure(lifecycle, fault):
    ticket, jobs, flow, repository = lifecycle
    flow.return_value.kickoff.return_value = {
        "other_ticket": TicketResult(ticket_id=uuid4(), disposition="initialise"),
        "already_closed": TicketResult(
            ticket_id=ticket, disposition="closed", state_version=8, closure_reason="declined",
        ),
        "invalid": None,
    }[fault]
    with pytest.raises(ValueError, match="routing result"):
        TicketFlowManager(jobs).run_ticket(ticket)
    repository.assert_not_called()


def test_initialisation_cannot_loop(lifecycle):
    ticket, jobs, flow, repository = lifecycle
    flow.return_value.kickoff.return_value = TicketResult(ticket_id=ticket, disposition="initialise")
    with pytest.raises(ValueError, match="after commit"):
        TicketFlowManager(jobs).run_ticket(ticket)
    repository.return_value.initialise_ticket.assert_called_once_with(ticket)


def test_stop_before_dispatch_leaves_ticket_untouched(lifecycle):
    ticket, jobs, flow, repository = lifecycle
    assert TicketFlowManager(jobs).run_ticket(ticket, should_stop=lambda: True).disposition == "no_work"
    flow.assert_not_called()
    repository.assert_not_called()
