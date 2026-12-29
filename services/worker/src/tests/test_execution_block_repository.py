"""Execution block persistence tests (mocked transactions, PostgreSQL SQL)."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from backend_core.db.models.ticket import Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock


@pytest.fixture
def case():
    ticket_id = uuid4()
    ticket = Ticket(id=ticket_id, execution_block=None)
    block = ExecutionBlock(
        id=uuid4(),
        error=ErrorData(code="invalid_state", message="State cannot be validated."),
        created_at=datetime(2026, 12, 23, tzinfo=timezone.utc),
    )
    session = Mock(spec=Session)
    session.in_transaction.return_value = True
    result = session.execute.return_value
    result.one_or_none.return_value = SimpleNamespace(Ticket=ticket, is_blocked=False)
    return SimpleNamespace(
        ticket=ticket, ticket_id=ticket_id, block=block, session=session,
        result=result, repository=ExecutionBlockRepository(session),
    )


def save_block(case, payload, *, present=True):
    case.ticket.execution_block = deepcopy(payload)
    case.result.one_or_none.return_value = SimpleNamespace(Ticket=case.ticket, is_blocked=present)


def assert_query(case, *, locked):
    case.session.execute.assert_called_once()
    query = case.session.execute.call_args.args[0]
    compiled = query.compile(dialect=postgresql.dialect())
    sql = str(compiled).upper()
    assert "NEATJOY.TICKETS" in sql
    assert "EXECUTION_BLOCK IS NOT NULL AS IS_BLOCKED" in sql
    assert "WHERE NEATJOY.TICKETS.ID =" in sql
    assert case.ticket_id in compiled.params.values()
    assert ("FOR UPDATE" in sql) == locked
    assert query.get_execution_options()["populate_existing"] is True
    assert "NEATJOY.STATES" not in sql


def assert_transaction_owned_by_caller(case):
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
    case.session.begin.assert_not_called()


def assert_no_write(case, before):
    assert case.ticket.execution_block == before
    case.session.flush.assert_not_called()
    case.session.add.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.delete.assert_not_called()
    assert_transaction_owned_by_caller(case)


def invoke(case, operation):
    if operation == "get":
        return case.repository.get_execution_block(case.ticket_id)
    if operation == "set":
        return case.repository.set_execution_block(case.ticket_id, case.block)
    return case.repository.clear_execution_block(case.ticket_id, case.block)


@pytest.mark.parametrize("operation", ["get", "set", "clear"])
def test_requires_active_transaction(case, operation):
    case.session.in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="An active transaction is required"):
        invoke(case, operation)
    case.session.execute.assert_not_called()
    assert_no_write(case, None)


@pytest.mark.parametrize("operation", ["get", "set", "clear"])
def test_missing_ticket(case, operation):
    case.result.one_or_none.return_value = None
    with pytest.raises(LookupError, match="Ticket not found"):
        invoke(case, operation)
    assert_query(case, locked=operation != "get")
    assert_no_write(case, None)


@pytest.mark.parametrize("for_update", [False, True], ids=["discovery", "recovery_lock"])
@pytest.mark.parametrize("blocked", [False, True], ids=["unblocked", "blocked"])
def test_get_execution_block(case, for_update, blocked):
    before = case.block.model_dump(mode="json") if blocked else None
    save_block(case, before, present=blocked)
    result = case.repository.get_execution_block(case.ticket_id, for_update=for_update)
    if blocked:
        assert result == case.block
        assert result is not case.block
        result.error.message = "Changed by caller."
    else:
        assert result is None
    assert_query(case, locked=for_update)
    assert_no_write(case, before)


@pytest.mark.parametrize("payload", [{}, {"unexpected": True}, [], None, False, "invalid"],
                         ids=["empty_object", "invalid_object", "array", "json_null", "false", "string"])
def test_read_malformed_non_null_block_fails_closed(case, payload):
    # Some payloads are impossible under the current CHECK constraint; the
    # SQL presence predicate still prevents interpreting them as unblocked.
    save_block(case, payload, present=True)
    with pytest.raises(ValidationError):
        case.repository.get_execution_block(case.ticket_id)
    assert_query(case, locked=False)
    assert_no_write(case, payload)


@pytest.mark.parametrize("kind", ["manual", "reconcile", "claim_retry", "step_retry"])
def test_set_execution_block(case, kind):
    if kind != "manual":
        case.block = ExecutionBlock(
            id=uuid4(), job_id=uuid4(), step_key="charge_customer",
            source_step_run_id=None if kind == "claim_retry" else uuid4(),
            policy="reconcile" if kind == "reconcile" else "retry",
            error=ErrorData(code="external_result_unknown", message="Result is uncertain."),
            created_at=case.block.created_at,
        )
    expected = case.block.model_dump(mode="json")
    saved = case.repository.set_execution_block(case.ticket_id, case.block)
    assert saved == case.block
    assert saved is not case.block
    assert case.ticket.execution_block == expected
    assert ExecutionBlock.model_validate(case.ticket.execution_block) == saved
    assert_query(case, locked=True)
    case.session.flush.assert_called_once_with()
    assert_transaction_owned_by_caller(case)
    # Neither the caller's model nor the returned snapshot can change JSON.
    saved.error.message = "Changed returned snapshot."
    case.block.error.message = "Changed original model."
    assert case.ticket.execution_block == expected


@pytest.mark.parametrize("kind", ["identical", "different", "empty", "invalid", "json_null"])
def test_set_never_overwrites(case, kind):
    payload = case.block.model_dump(mode="json")
    if kind == "different":
        payload["error"]["message"] = "A different existing block."
    elif kind == "empty":
        payload = {}
    elif kind == "invalid":
        payload = {"unexpected": True}
    elif kind == "json_null":
        payload = None
    save_block(case, payload, present=True)
    with pytest.raises(ValueError, match="Ticket already has an execution block"):
        case.repository.set_execution_block(case.ticket_id, case.block)
    assert_query(case, locked=True)
    assert_no_write(case, payload)


@pytest.mark.parametrize("operation", ["set", "clear"])
@pytest.mark.parametrize("kind", ["raw_dict", "none", "invalid_policy", "invalid_nested_error", "naive_datetime"])
def test_revalidates_block_before_database_access(case, operation, kind):
    if kind == "raw_dict":
        invalid = case.block.model_dump(mode="json")
    elif kind == "none":
        invalid = None
    elif kind == "invalid_policy":
        invalid = case.block.model_copy(update={"policy": "retry"})
    elif kind == "invalid_nested_error":
        invalid = case.block.model_copy(deep=True)
        invalid.error.code = "INVALID_CODE"
    else:
        invalid = case.block.model_copy(update={"created_at": datetime(2026, 12, 23)})
    error = TypeError if kind in ("raw_dict", "none") else ValidationError
    before = case.block.model_dump(mode="json")
    save_block(case, before if operation == "clear" else None, present=operation == "clear")
    before = deepcopy(case.ticket.execution_block)
    method = case.repository.set_execution_block if operation == "set" else case.repository.clear_execution_block
    with pytest.raises(error):
        method(case.ticket_id, invalid)
    case.session.execute.assert_not_called()
    assert_no_write(case, before)


def test_clear_matching_execution_block(case):
    save_block(case, case.block.model_dump(mode="json"))
    assert case.repository.clear_execution_block(case.ticket_id, case.block) is None
    assert case.ticket.execution_block is None
    assert_query(case, locked=True)
    case.session.flush.assert_called_once_with()
    assert_transaction_owned_by_caller(case)
    assert Ticket.__table__.c.execution_block.type.none_as_null is True


def test_clear_requires_existing_block(case):
    with pytest.raises(ValueError, match="Ticket has no execution block"):
        case.repository.clear_execution_block(case.ticket_id, case.block)
    assert_query(case, locked=True)
    assert_no_write(case, None)


@pytest.mark.parametrize("new_time", [None, "2026-12-23T00:01:00Z"])
def test_clear_rejects_removed_or_changed_schedule(case, new_time):
    expected = case.block.model_copy(update={"not_before": case.block.created_at + timedelta(seconds=30)})
    actual = case.block.model_dump(mode="json")
    if new_time is not None:
        actual["not_before"] = new_time
    save_block(case, actual)
    with pytest.raises(ValueError, match="Ticket execution block has changed"):
        case.repository.clear_execution_block(case.ticket_id, expected)
    assert_no_write(case, actual)


@pytest.mark.parametrize("change", ["id", "missing_id", "created_at", "error_code", "error_message", "job_id", "new_field", "missing_field", "policy", "empty", "json_null"])
def test_clear_rejects_changed_or_invalid_block(case, change):
    before = case.block.model_dump(mode="json")
    if change == "id":
        before["id"] = str(uuid4())
    elif change == "missing_id":
        del before["id"]
    elif change == "created_at":
        before["created_at"] = (case.block.created_at + timedelta(seconds=1)).isoformat()
    elif change == "error_code":
        before["error"]["code"] = "inconsistent_history"
    elif change == "error_message":
        before["error"]["message"] = "A new block."
    elif change == "job_id":
        before["job_id"] = str(uuid4())
    elif change == "new_field":
        before["unknown"] = True
    elif change == "missing_field":
        del before["job_id"]
    elif change == "policy":
        before["policy"] = "retry"
    elif change == "empty":
        before = {}
    else:
        before = None
    save_block(case, before, present=True)
    with pytest.raises(ValueError, match="Ticket execution block has changed"):
        case.repository.clear_execution_block(case.ticket_id, case.block)
    assert_query(case, locked=True)
    assert_no_write(case, before)


def test_clear_rechecks_after_discovery(case):
    original = case.block.model_dump(mode="json")
    save_block(case, original)
    expected = case.repository.get_execution_block(case.ticket_id)
    case.session.reset_mock()
    # Simulate the refreshed row returned after another transaction changes
    # the block between the discovery read and the locked clearing read.
    replacement = deepcopy(original)
    replacement["created_at"] = "2026-12-24T00:00:00Z"
    save_block(case, replacement)
    with pytest.raises(ValueError, match="Ticket execution block has changed"):
        case.repository.clear_execution_block(case.ticket_id, expected)
    assert_query(case, locked=True)
    assert_no_write(case, replacement)


@pytest.mark.parametrize("operation", ["set", "clear"])
def test_flush_failure_propagates(case, operation):
    if operation == "clear":
        save_block(case, case.block.model_dump(mode="json"))
    case.session.flush.side_effect = RuntimeError("Flush failed")
    with pytest.raises(RuntimeError, match="Flush failed"):
        invoke(case, operation)
    assert_query(case, locked=True)
    case.session.flush.assert_called_once_with()
    assert_transaction_owned_by_caller(case)
    # Rollback belongs to the caller. A mock cannot simulate DB rollback.


@pytest.mark.parametrize("operation", ["set", "stage"])
@pytest.mark.parametrize("policy", ["manual", "reconcile"])
def test_new_block_requires_explicit_id(case, operation, policy):
    fields = {} if policy == "manual" else dict(
        job_id=uuid4(), step_key="charge_customer", source_step_run_id=uuid4(),
    )
    block = ExecutionBlock(policy=policy, error=case.block.error,
                           created_at=case.block.created_at, **fields)
    method = (case.repository.set_execution_block if operation == "set"
              else case.repository.stage_execution_block)
    with pytest.raises(ValueError, match="requires an explicit id"):
        method(case.ticket_id, block)
    case.session.execute.assert_not_called()
    assert_no_write(case, None)


@pytest.mark.parametrize("policy", ["manual", "reconcile"])
@pytest.mark.parametrize("explicit_null", [False, True])
def test_read_and_clear_legacy_block(case, policy, explicit_null):
    fields = {} if policy == "manual" else dict(
        job_id=uuid4(), step_key="charge_customer", source_step_run_id=uuid4(),
    )
    legacy = ExecutionBlock(policy=policy, error=case.block.error,
                            created_at=case.block.created_at, **fields)
    payload = legacy.model_dump(mode="json")
    if not explicit_null:
        del payload["id"]
    save_block(case, payload)
    loaded = case.repository.get_execution_block(case.ticket_id, for_update=True)
    assert loaded == legacy and loaded.id is None
    assert_query(case, locked=True)
    assert_no_write(case, payload)
    case.session.reset_mock()
    case.repository.clear_execution_block(case.ticket_id, loaded)
    assert case.ticket.execution_block is None
    assert_query(case, locked=True)
    case.session.flush.assert_called_once_with()
    assert_transaction_owned_by_caller(case)


def test_legacy_expected_block_cannot_clear_identified_replacement(case):
    legacy = case.block.model_copy(update={"id": None})
    payload = case.block.model_dump(mode="json")
    save_block(case, payload)
    with pytest.raises(ValueError, match="Ticket execution block has changed"):
        case.repository.clear_execution_block(case.ticket_id, legacy)
    assert_no_write(case, payload)


def test_legacy_clear_still_rejects_noncanonical_other_fields(case):
    legacy = case.block.model_copy(update={"id": None})
    payload = legacy.model_dump(mode="json")
    del payload["id"]
    del payload["job_id"]
    save_block(case, payload)
    with pytest.raises(ValueError, match="Ticket execution block has changed"):
        case.repository.clear_execution_block(case.ticket_id, legacy)
    assert_no_write(case, payload)


@pytest.mark.parametrize("source_present", [False, True])
def test_stage_retry_block_without_flush(case, source_present):
    block = ExecutionBlock(id=uuid4(), job_id=uuid4(), step_key="charge_customer",
                           source_step_run_id=uuid4() if source_present else None,
                           policy="retry", created_at=case.block.created_at, error=case.block.error)
    assert case.repository.stage_execution_block(case.ticket_id, block) == block
    assert case.ticket.execution_block == block.model_dump(mode="json")
    assert_query(case, locked=True)
    case.session.flush.assert_not_called()
    assert_transaction_owned_by_caller(case)


def test_read_retry_block_without_id_fails_closed(case):
    payload = case.block.model_dump(mode="json")
    payload.update(policy="retry", job_id=str(uuid4()), step_key="charge_customer")
    del payload["id"]
    save_block(case, payload)
    with pytest.raises(ValidationError, match="Retry policy requires an execution block id"):
        case.repository.get_execution_block(case.ticket_id)
    assert_no_write(case, payload)
