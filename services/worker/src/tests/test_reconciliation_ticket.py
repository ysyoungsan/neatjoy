"""One independent investigation per uncertain Step, on migrated PostgreSQL."""

from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from backend_core.db.models import JobAttempt, StepRun, Ticket, TicketType
from backend_core.repositories.recovery import RecoveryCandidate
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.services.ticket_service import TicketService

from .test_job_attempt_integration import _read_execution_rows, _snapshot
from .test_recovery_discovery import _discover
from .test_step_retry_recovery import _interrupt, _recover, _service
from .test_ticket import _execution_messages


pytestmark = pytest.mark.usefixtures("require_pgmq")


def _configure(session):
    script = Path(__file__).resolve().parents[4] / "infra/local/reconciliation.sql"
    session.execute(text(script.read_text(encoding="utf-8")))


def _held(session, policy="reconcile"):
    case, started = _interrupt(session, policy=policy, limit=0, second=True)
    _recover(session, _service(session), case, started)
    with session.begin():
        block = ExecutionBlock.model_validate(session.get(Ticket, case.ticket_id).execution_block)
        _configure(session)
    return case, block


def _investigation(session, block):
    return session.scalars(select(Ticket).where(Ticket.request_key == f"reconciliation:{block.id}")).one_or_none()


@pytest.mark.parametrize("first", ["system", "owner"])
def test_system_and_owner_keep_first_request_and_original_progress(db_session, first):
    case, block = _held(db_session)
    before = _snapshot(db_session, case)
    owner_id, verify = uuid4(), Mock(return_value=True)
    service = TicketService(db_session)
    args = dict(ticket_id=case.ticket_id, block_id=block.id)
    owner = dict(initiated_by="owner", owner_id=owner_id, verify_owner=verify)
    with db_session.begin():
        candidate = _discover(db_session, case)
        assert candidate == RecoveryCandidate(case.ticket_id, "reconcile", block_id=block.id)
        if first == "owner":
            service.create_reconciliation_ticket(**args, **owner)
    with db_session.begin():
        assert _service(db_session).recover_candidate(candidate) == "requested"
        ticket = _investigation(db_session, block)
        assert ticket.id != case.ticket_id
        assert ticket.request_json == {
            "source_ticket_id": str(case.ticket_id), "source_job_id": str(case.job_id),
            "source_job_attempt_id": str(case.attempt_id), "source_step_run_id": str(block.source_step_run_id),
            "execution_block_id": str(block.id), "initiated_by": first,
            **({"owner_id": str(owner_id)} if first == "owner" else {}),
        }
        assert _discover(db_session, case) is None
        assert not _read_execution_rows(db_session, ticket.id)["states"]
        assert service.create_reconciliation_ticket(**args, **owner).id == ticket.id
        assert _execution_messages(db_session, ticket.id) == [
            {"schema_version": 1, "message_type": "ticket_created", "ticket_id": str(ticket.id)},
        ]
        verify.assert_called_with(db_session, owner_id, case.ticket_id)
    assert _snapshot(db_session, case) == before


def test_manual_block_requires_owner_authorisation_on_every_request(db_session):
    case, block = _held(db_session, "manual")
    create = TicketService(db_session).create_reconciliation_ticket
    args = dict(ticket_id=case.ticket_id, block_id=block.id)
    with db_session.begin():
        with pytest.raises(ValueError, match="create_reconciliation_ticket"):
            TicketService(db_session).create_ticket(
                ticket_type_key="reconciliation", request_key=f"reconciliation:{block.id}", request_json={},
            )
        assert create(**args, initiated_by="system") is None
        assert _investigation(db_session, block) is None
        args.update(initiated_by="owner", owner_id=uuid4())
        with pytest.raises(PermissionError):
            create(**args)
        ticket = create(**args, verify_owner=lambda *_: True)
        assert ticket.request_json["initiated_by"] == "owner"
        with pytest.raises(PermissionError):
            create(**args, verify_owner=lambda *_: False)
        assert _investigation(db_session, block).id == ticket.id


@pytest.mark.parametrize("fault", ["replacement", "future", "other_run", "bad_operation", "resolved", "policy"])
def test_recheck_exact_interruption_under_lock(db_session, fault):
    case, block = _held(db_session, "manual" if fault == "policy" else "reconcile")
    candidate = RecoveryCandidate(case.ticket_id, "reconcile", block_id=block.id)
    with db_session.begin():
        ticket = db_session.get(Ticket, case.ticket_id)
        if fault == "replacement":
            ticket.execution_block = {**ticket.execution_block, "id": str(uuid4())}
        elif fault == "future":
            later = block.model_copy(update={"not_before": block.created_at + timedelta(hours=1)})
            ticket.execution_block = later.model_dump(mode="json")
        elif fault == "other_run":
            ticket.execution_block = {**ticket.execution_block, "source_step_run_id": str(uuid4())}
        elif fault == "bad_operation":
            db_session.get(StepRun, block.source_step_run_id).operation_key = "unrelated"
        elif fault == "resolved":
            db_session.get(JobAttempt, case.attempt_id).recovery_json = {
                "resolution": "expired_ownership_released", "resolved_by": "system",
                "resolved_at": ticket.execution_block["created_at"],
            }
        else:
            ticket.execution_block = {**ticket.execution_block, "policy": "reconcile"}
    before = _snapshot(db_session, case)
    with db_session.begin():
        if fault in ("replacement", "future"):
            assert _service(db_session).recover_candidate(candidate) == "no_work"
        else:
            with pytest.raises(ValueError, match="StepRun|Pinned Step"):
                _service(db_session).recover_candidate(candidate)
        assert _investigation(db_session, block) is None
    assert _snapshot(db_session, case) == before


def test_missing_type_retains_block_and_rollback_allows_later_creation(db_session):
    case, _ = _interrupt(db_session, policy="reconcile", limit=0)
    service = _service(db_session)
    with db_session.begin():
        _configure(db_session)
        kind = db_session.scalars(select(TicketType).where(
            TicketType.key == "reconciliation", TicketType.is_active,
        )).one()
        kind.is_active = False
        type_id = kind.id
    with db_session.begin():
        assert service.recover_candidate(_discover(db_session, case)) == "reconcile"
    with db_session.begin():
        candidate = _discover(db_session, case)
        assert candidate.kind == "reconcile"
        db_session.get(TicketType, type_id).is_active = True
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="rollback"), db_session.begin():
        assert service.recover_candidate(candidate) == "requested"
        raise RuntimeError("rollback")
    with db_session.begin():
        assert _discover(db_session, case) == candidate
        assert service.recover_candidate(candidate) == "requested"
    assert _snapshot(db_session, case) == before


def test_request_key_collision_cannot_retarget_an_investigation(db_session):
    case, block = _held(db_session)
    candidate = RecoveryCandidate(case.ticket_id, "reconcile", block_id=block.id)
    with db_session.begin():
        assert _service(db_session).recover_candidate(candidate) == "requested"
        ticket = _investigation(db_session, block)
        ticket.request_json = {**ticket.request_json, "source_job_attempt_id": str(uuid4())}
    with pytest.raises(ValueError, match="different Ticket request"), db_session.begin():
        _service(db_session).recover_candidate(candidate)
