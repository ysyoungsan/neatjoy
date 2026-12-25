"""RecoveryAction persistence tests: real contracts/ORM, mocked Session.

Queries are compiled for PostgreSQL. No database ownership, handler calls,
actual commits, budget authorisation or rollback effects are simulated.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend_core.db.models.recovery_action import RecoveryAction
from backend_core.repositories.recovery_action import RecoveryActionRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery_action import RecoveryActionData


KINDS = ["job_reclaim", "step_retry", "reconciliation"]


@pytest.fixture(params=KINDS)
def case(request):
    return make_case(request.param)


def make_case(kind="step_retry"):
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    ticket_id, job_id, action_id, block_id, source_attempt = [uuid4() for _ in range(5)]
    source_run = None if kind == "job_reclaim" else uuid4()
    target_run = None if kind == "job_reclaim" else uuid4()
    action = RecoveryActionData(
        id=action_id, job_id=job_id, kind=kind, step_key="generate_quote",
        execution_block_id=block_id, source_job_attempt_id=source_attempt,
        source_step_run_id=source_run, created_at=now - timedelta(seconds=15), not_before=now,
    )
    block = ExecutionBlock(
        id=block_id, job_id=job_id, step_key=action.step_key, source_step_run_id=source_run,
        error=ErrorData(code="lease_expired", message="Execution lease has expired."),
        policy="reconcile" if kind == "reconciliation" else "retry",
        created_at=now - timedelta(seconds=30),
    )
    ticket = SimpleNamespace(execution_block=block.model_dump(mode="json"))
    row = RecoveryAction(**action.model_dump(mode="python"))
    session = MagicMock(spec=Session)
    session.in_transaction.return_value = True
    session.execute.return_value.one_or_none.return_value = (ticket, True)
    session.scalar.return_value = row
    return SimpleNamespace(
        repo=RecoveryActionRepository(session), session=session, ticket_id=ticket_id,
        ticket=ticket, action=action, block=block, row=row, now=now,
        target_attempt=uuid4(), target_run=target_run,
    )


def snapshot(row):
    return {column.key: deepcopy(getattr(row, column.key)) for column in row.__table__.columns}


def sql(query):
    return str(query.compile(dialect=postgresql.dialect())).upper()


def params(query):
    return list(query.compile(dialect=postgresql.dialect()).params.values())


def read_queries(case):
    return [(call[0], call.args[0]) for call in case.session.mock_calls if call[0] in ("execute", "scalar")]


def assert_caller_transaction(case):
    for method in ("begin", "commit", "rollback", "delete", "add_all"):
        getattr(case.session, method).assert_not_called()


def assert_no_writes(case):
    case.session.add.assert_not_called()
    case.session.flush.assert_not_called()
    assert_caller_transaction(case)


def assert_rejected(case, call, error, message):
    before = snapshot(case.row)
    block_before = deepcopy(case.ticket.execution_block)
    with pytest.raises(error, match=message):
        call()
    assert snapshot(case.row) == before
    assert case.ticket.execution_block == block_before
    assert_no_writes(case)


def assert_action_query(case, query, *, by_block=False, locked=False):
    compiled = sql(query)
    assert "JOIN NEATJOY.JOBS" in compiled
    assert "NEATJOY.JOBS.TICKET_ID =" in compiled
    column = "EXECUTION_BLOCK_ID" if by_block else "ID"
    assert f"NEATJOY.RECOVERY_ACTIONS.{column} =" in compiled
    assert set(params(query)) == {case.ticket_id, case.action.execution_block_id if by_block else case.action.id}
    assert query.get_execution_options()["populate_existing"] is True
    assert ("FOR UPDATE" in compiled) == locked
    if locked:
        assert "FOR UPDATE OF RECOVERY_ACTIONS" in compiled.replace("NEATJOY.", "")


def assert_ticket_lock(case, query, *, block=False):
    compiled = sql(query)
    assert "NEATJOY.TICKETS.ID =" in compiled
    assert "FOR UPDATE" in compiled
    assert params(query) == [case.ticket_id]
    if block:
        assert "EXECUTION_BLOCK IS NOT NULL" in compiled
        assert query.get_execution_options()["populate_existing"] is True


def create(case, action=None):
    return case.repo.create_action(ticket_id=case.ticket_id, action=case.action if action is None else action)


def authorise_args(case):
    return dict(ticket_id=case.ticket_id, action_id=case.action.id,
                execution_block_id=case.action.execution_block_id,
                target_job_attempt_id=case.target_attempt, target_step_run_id=case.target_run)


def authorise(case, **overrides):
    return case.repo.authorise_action(**(authorise_args(case) | overrides))


def cancel(case):
    return case.repo.cancel_action(ticket_id=case.ticket_id, action_id=case.action.id)


@pytest.mark.parametrize("method", ["get_action", "get_action_by_block"])
@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("present", [False, True])
def test_scoped_action_reads(method, locked, present):
    case = make_case()
    row = case.row if present else None
    case.session.scalar.side_effect = [case.ticket_id, row] if locked else [row]
    args = {"action_id": case.action.id} if method == "get_action" else {"execution_block_id": case.action.execution_block_id}
    found = getattr(case.repo, method)(ticket_id=case.ticket_id, for_update=locked, **args)
    assert found == (case.action if present else None)
    if present:
        assert found is not case.action
    queries = read_queries(case)
    assert len(queries) == (2 if locked else 1)
    if locked:
        assert_ticket_lock(case, queries[0][1])
    assert_action_query(case, queries[-1][1], by_block=method.endswith("by_block"), locked=locked)
    case.session.no_autoflush.__enter__.assert_called_once()
    assert_no_writes(case)


@pytest.mark.parametrize("method", ["get_action", "get_action_by_block"])
def test_locked_read_missing_ticket(method):
    case = make_case()
    case.session.scalar.return_value = None
    args = {"action_id": case.action.id} if method == "get_action" else {"execution_block_id": case.action.execution_block_id}
    assert_rejected(case, lambda: getattr(case.repo, method)(ticket_id=case.ticket_id, for_update=True, **args),
                    LookupError, "Ticket not found")
    case.session.scalar.assert_called_once()


@pytest.mark.parametrize("state", ["authorised", "cancelled"])
def test_get_by_block_includes_terminal_actions(state):
    case = make_case()
    if state == "authorised":
        case.row.authorised_at = case.now
        case.row.target_job_attempt_id = case.target_attempt
        case.row.target_step_run_id = case.target_run
    else:
        case.row.cancelled_at = case.now
    result = case.repo.get_action_by_block(ticket_id=case.ticket_id, execution_block_id=case.action.execution_block_id)
    assert getattr(result, f"{state}_at") == case.now
    assert_no_writes(case)


def test_invalid_persisted_action_fails_validation():
    case = make_case()
    case.row.source_step_run_id = None
    with pytest.raises(ValidationError, match="source_step_run_id"):
        case.repo.get_action(ticket_id=case.ticket_id, action_id=case.action.id)
    assert_no_writes(case)


def test_create_pending_action(case):
    case.session.scalar.side_effect = [None, case.action.source_job_attempt_id]
    saved = create(case)
    assert saved == case.action and saved is not case.action
    case.session.add.assert_called_once()
    row = case.session.add.call_args.args[0]
    assert isinstance(row, RecoveryAction)
    assert snapshot(row) == case.action.model_dump(mode="python")
    case.session.flush.assert_called_once_with()
    queries = read_queries(case)
    assert [method for method, _ in queries] == ["execute", "scalar", "scalar"]
    assert_ticket_lock(case, queries[0][1], block=True)
    assert_action_query(case, queries[1][1], by_block=True, locked=True)
    source = queries[2][1]
    expected = {case.ticket_id, case.action.job_id, case.action.source_job_attempt_id}
    assert "JOIN NEATJOY.JOBS" in sql(source)
    assert "NEATJOY.JOBS.TICKET_ID =" in sql(source)
    assert "NEATJOY.JOB_ATTEMPTS.JOB_ID =" in sql(source)
    if case.action.source_step_run_id is not None:
        assert "JOIN NEATJOY.STEP_RUNS ON NEATJOY.STEP_RUNS.JOB_ATTEMPT_ID = NEATJOY.JOB_ATTEMPTS.ID" in sql(source)
        expected.update((case.action.source_step_run_id, case.action.step_key))
    else:
        assert "STEP_RUNS" not in sql(source)
    assert set(params(source)) == expected
    assert case.ticket.execution_block == case.block.model_dump(mode="json")
    assert_caller_transaction(case)


@pytest.mark.parametrize("problem,message", [
    ("wrong_block", "execution block has changed"), ("missing_block", "execution block has changed"),
    ("legacy", "execution block has changed"), ("job_id", "block scope"),
    ("step_key", "block scope"), ("source_step_run_id", "block scope"),
    ("manual", "block policy"), ("reconcile", "block policy"),
    ("time", "cannot precede its execution block"),
])
def test_create_rejects_incompatible_block(problem, message):
    case = make_case()
    if problem == "missing_block":
        case.ticket.execution_block = None
        case.session.execute.return_value.one_or_none.return_value = (case.ticket, False)
    elif problem == "legacy":
        case.ticket.execution_block.update(id=None, policy="manual")
    elif problem == "wrong_block":
        case.ticket.execution_block["id"] = str(uuid4())
    elif problem in ("job_id", "source_step_run_id"):
        case.ticket.execution_block[problem] = str(uuid4())
    elif problem == "step_key":
        case.ticket.execution_block[problem] = "different_step"
    elif problem in ("manual", "reconcile"):
        case.ticket.execution_block["policy"] = problem
    else:
        case.ticket.execution_block["created_at"] = case.now.isoformat()
    assert_rejected(case, lambda: create(case), ValueError, message)
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("state", ["pending", "authorised", "cancelled"])
def test_create_rejects_duplicate_block_action(state):
    case = make_case()
    if state == "authorised":
        case.row.authorised_at = case.now
        case.row.target_job_attempt_id = case.target_attempt
        case.row.target_step_run_id = case.target_run
    elif state == "cancelled":
        case.row.cancelled_at = case.now
    case.session.scalar.return_value = case.row
    assert_rejected(case, lambda: create(case), ValueError, "already exists for execution block")
    case.session.scalar.assert_called_once()


def test_create_rejects_non_pending_or_invalid_contract():
    case = make_case()
    for action, error, message in (
        (case.action.model_dump(), TypeError, "RecoveryActionData"),
        (case.action.model_copy(update={"cancelled_at": case.now}), ValueError, "not pending"),
        (case.action.model_copy(update={"authorised_at": case.now, "target_job_attempt_id": case.target_attempt,
                                       "target_step_run_id": case.target_run}), ValueError, "not pending"),
        (case.action.model_copy(update={"not_before": case.action.created_at - timedelta(seconds=1)}),
         ValidationError, "not_before"),
    ):
        assert_rejected(case, lambda: create(case, action), error, message)
    case.session.execute.assert_not_called()
    case.session.scalar.assert_not_called()


def test_create_requires_matching_source_reference(case):
    case.session.scalar.side_effect = [None, None]
    assert_rejected(case, lambda: create(case), ValueError, "source execution reference")


def test_create_duplicate_primary_key_or_global_block_constraint_propagates():
    case = make_case()
    case.session.scalar.side_effect = [None, case.action.source_job_attempt_id]
    case.session.flush.side_effect = IntegrityError("INSERT", {}, RuntimeError("unique violation"))
    with pytest.raises(IntegrityError):
        create(case)
    assert_caller_transaction(case)


@pytest.mark.parametrize("count", [0, 2])
def test_count_only_authorised_actions(case, count):
    key = None if case.action.kind == "job_reclaim" else case.action.step_key
    case.session.scalar.return_value = count
    assert case.repo.count_authorised_actions(ticket_id=case.ticket_id, job_id=case.action.job_id,
                                             kind=case.action.kind, step_key=key) == count
    query = case.session.scalar.call_args.args[0]
    compiled = sql(query)
    assert "COUNT(NEATJOY.RECOVERY_ACTIONS.ID)" in compiled
    assert "LEFT OUTER JOIN NEATJOY.RECOVERY_ACTIONS" in compiled
    assert "NEATJOY.RECOVERY_ACTIONS.AUTHORISED_AT IS NOT NULL" in compiled.split("WHERE")[0]
    assert "NEATJOY.JOBS.TICKET_ID =" in compiled and "NEATJOY.JOBS.ID =" in compiled
    assert "GROUP BY NEATJOY.JOBS.ID" in compiled
    expected = {case.ticket_id, case.action.job_id, case.action.kind}
    if key is not None:
        expected.add(key)
    assert set(params(query)) == expected
    assert ("NEATJOY.RECOVERY_ACTIONS.STEP_KEY =" in compiled) == (key is not None)
    assert "FOR UPDATE" not in compiled and "JOB_ATTEMPTS" not in compiled
    assert_no_writes(case)


def test_count_wrong_ticket_or_missing_job_does_not_return_zero():
    case = make_case()
    case.session.scalar.return_value = None
    assert_rejected(case, lambda: case.repo.count_authorised_actions(
        ticket_id=case.ticket_id, job_id=case.action.job_id, kind="job_reclaim"), LookupError, "Job not found for Ticket")


@pytest.mark.parametrize("kind,key", [("job_reclaim", "step"), ("step_retry", None), ("reconciliation", None),
                                      ("step_retry", "bad-key"), ("reconciliation", "a" * 101),
                                      ("step_retry", 123), ("unknown", "step")])
def test_count_rejects_invalid_scope(kind, key):
    case = make_case()
    with pytest.raises(ValueError):
        case.repo.count_authorised_actions(ticket_id=case.ticket_id, job_id=case.action.job_id,
                                           kind=kind, step_key=key)
    case.session.scalar.assert_not_called()
    assert_no_writes(case)


@pytest.mark.parametrize("empty", [True, False])
def test_due_discovery_returns_only_identifiers(empty):
    case = make_case()
    values = [] if empty else [(case.ticket_id, case.action.id), (uuid4(), uuid4())]
    case.session.execute.return_value.all.return_value = values
    assert case.repo.find_due_actions(limit=5) == values
    query = case.session.execute.call_args.args[0]
    compiled = sql(query)
    assert "SELECT NEATJOY.JOBS.TICKET_ID, NEATJOY.RECOVERY_ACTIONS.ID" in compiled
    assert "NEATJOY.RECOVERY_ACTIONS.AUTHORISED_AT IS NULL" in compiled
    assert "NEATJOY.RECOVERY_ACTIONS.CANCELLED_AT IS NULL" in compiled
    assert "NEATJOY.RECOVERY_ACTIONS.NOT_BEFORE <= STATEMENT_TIMESTAMP()" in compiled
    assert "ORDER BY NEATJOY.RECOVERY_ACTIONS.NOT_BEFORE, NEATJOY.RECOVERY_ACTIONS.ID" in compiled
    assert "LIMIT" in compiled and 5 in params(query)
    assert "FOR UPDATE" not in compiled
    assert_no_writes(case)


@pytest.mark.parametrize("limit", [True, 0, -1, 1.5, "10", None])
def test_due_discovery_requires_positive_limit(limit):
    case = make_case()
    assert_rejected(case, lambda: case.repo.find_due_actions(limit=limit), ValueError, "positive integer")
    case.session.execute.assert_not_called()


@pytest.mark.parametrize("delay", [0, 5], ids=["exact_due", "overdue"])
def test_authorise_action(case, delay):
    now = case.now + timedelta(seconds=delay)
    case.session.scalar.side_effect = [case.row, case.target_attempt, now]
    before = snapshot(case.row)
    expected = before | {"authorised_at": now, "target_job_attempt_id": case.target_attempt,
                         "target_step_run_id": case.target_run}

    def check_staged():
        assert snapshot(case.row) == expected
        assert case.ticket.execution_block == case.block.model_dump(mode="json")

    case.session.flush.side_effect = check_staged
    updated = authorise(case)
    assert updated == RecoveryActionData.model_validate(expected)
    check_staged()
    case.session.flush.assert_called_once_with()
    case.session.add.assert_not_called()
    assert_caller_transaction(case)
    queries = read_queries(case)
    assert [method for method, _ in queries] == ["execute", "scalar", "scalar", "scalar"]
    assert_ticket_lock(case, queries[0][1], block=True)
    assert_action_query(case, queries[1][1], locked=True)
    target_query = queries[2][1]
    expected_ids = {case.ticket_id, case.action.job_id, case.target_attempt}
    if case.target_run is not None:
        expected_ids.update((case.target_run, case.action.step_key))
        assert "STEP_RUNS.JOB_ATTEMPT_ID = NEATJOY.JOB_ATTEMPTS.ID" in sql(target_query)
    assert set(params(target_query)) == expected_ids
    assert "CLOCK_TIMESTAMP()" in sql(queries[-1][1])


@pytest.mark.parametrize("problem,message", [
    ("early", "authorised_at cannot precede not_before"),
    ("stale_id", "execution block has changed"),
    ("replaced_block", "execution block has changed"),
    ("missing_block", "execution block has changed"),
    ("changed_scope", "block scope"),
    ("manual", "block policy"),
    ("missing_action", "RecoveryAction not found for Ticket"),
    ("target_missing", "target execution reference"),
    ("same_attempt", "Source and target JobAttempt IDs must differ"),
    ("same_run", "Source and target StepRun IDs must differ"),
    ("missing_target_run", "target_step_run_id must match"),
])
def test_authorise_rejects_invalid_transition(problem, message):
    case = make_case()
    now = case.now
    args = {}
    error = LookupError if problem == "missing_action" else ValueError
    target = case.target_attempt
    row = case.row
    if problem == "early":
        now -= timedelta(microseconds=1)
    elif problem == "stale_id":
        args["execution_block_id"] = uuid4()
    elif problem == "replaced_block":
        case.ticket.execution_block["id"] = str(uuid4())
    elif problem == "missing_block":
        case.ticket.execution_block = None
        case.session.execute.return_value.one_or_none.return_value = (case.ticket, False)
    elif problem == "changed_scope":
        case.ticket.execution_block["step_key"] = "other_step"
    elif problem == "manual":
        case.ticket.execution_block["policy"] = "manual"
    elif problem == "missing_action":
        row = None
    elif problem == "target_missing":
        target = None
    elif problem == "same_attempt":
        args["target_job_attempt_id"] = case.action.source_job_attempt_id
    elif problem == "same_run":
        args["target_step_run_id"] = case.action.source_step_run_id
    else:
        args["target_step_run_id"] = None
    case.session.scalar.side_effect = [row, target, now]
    assert_rejected(case, lambda: authorise(case, **args), error, message)


def test_job_reclaim_cannot_link_target_step_run():
    case = make_case("job_reclaim")
    case.session.scalar.side_effect = [case.row, case.target_attempt, case.now]
    assert_rejected(case, lambda: authorise(case, target_step_run_id=uuid4()), ValidationError,
                    "target_step_run_id must match")


@pytest.mark.parametrize("terminal", ["authorised", "cancelled"])
@pytest.mark.parametrize("operation", ["authorise", "cancel"])
def test_terminal_actions_cannot_be_rewritten(terminal, operation):
    case = make_case()
    if terminal == "authorised":
        case.row.authorised_at = case.now
        case.row.target_job_attempt_id = case.target_attempt
        case.row.target_step_run_id = case.target_run
    else:
        case.row.cancelled_at = case.now
    if operation == "authorise":
        case.session.scalar.side_effect = [case.row]
        call = lambda: authorise(case)
    else:
        case.session.scalar.side_effect = [case.ticket_id, case.row]
        call = lambda: cancel(case)
    assert_rejected(case, call, ValueError, "not pending")


@pytest.mark.parametrize("block_payload", ["original", None, {}, "replaced"])
def test_cancel_pending_action_without_requiring_current_block(block_payload):
    case = make_case()
    if block_payload == "replaced":
        case.ticket.execution_block["id"] = str(uuid4())
    elif block_payload != "original":
        case.ticket.execution_block = block_payload
    before = snapshot(case.row)
    block_before = deepcopy(case.ticket.execution_block)
    # Cancellation before due time is allowed, provided it follows creation.
    now = case.action.created_at + timedelta(seconds=1)
    case.session.scalar.side_effect = [case.ticket_id, case.row, now]
    result = cancel(case)
    assert result == RecoveryActionData.model_validate(before | {"cancelled_at": now})
    assert snapshot(case.row) == before | {"cancelled_at": now}
    assert case.ticket.execution_block == block_before
    queries = read_queries(case)
    assert [method for method, _ in queries] == ["scalar", "scalar", "scalar"]
    assert_ticket_lock(case, queries[0][1])
    assert_action_query(case, queries[1][1], locked=True)
    assert "CLOCK_TIMESTAMP()" in sql(queries[2][1])
    case.session.flush.assert_called_once_with()
    assert_caller_transaction(case)


@pytest.mark.parametrize("problem,message,error", [
    ("missing_ticket", "Ticket not found", LookupError),
    ("missing_action", "RecoveryAction not found for Ticket", LookupError),
    ("time", "cancelled_at cannot precede created_at", ValidationError),
])
def test_cancel_invalid_transition(problem, message, error):
    case = make_case()
    case.session.scalar.side_effect = [
        None if problem == "missing_ticket" else case.ticket_id,
        None if problem == "missing_action" else case.row,
        case.action.created_at - timedelta(seconds=1) if problem == "time" else case.now,
    ]
    assert_rejected(case, lambda: cancel(case), error, message)


def calls(case):
    return {
        "get_action": lambda: case.repo.get_action(ticket_id=case.ticket_id, action_id=case.action.id),
        "get_action_by_block": lambda: case.repo.get_action_by_block(ticket_id=case.ticket_id, execution_block_id=case.action.execution_block_id),
        "create_action": lambda: create(case),
        "count_authorised_actions": lambda: case.repo.count_authorised_actions(ticket_id=case.ticket_id, job_id=case.action.job_id, kind="job_reclaim"),
        "find_due_actions": lambda: case.repo.find_due_actions(),
        "authorise_action": lambda: authorise(case),
        "cancel_action": lambda: cancel(case),
    }


@pytest.mark.parametrize("method", ["get_action", "get_action_by_block", "create_action", "count_authorised_actions",
                                    "find_due_actions", "authorise_action", "cancel_action"])
def test_requires_active_transaction(method):
    case = make_case()
    case.session.in_transaction.return_value = False
    assert_rejected(case, calls(case)[method], RuntimeError, "active transaction")
    case.session.execute.assert_not_called()
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("field", ["ticket_id", "action_id", "execution_block_id", "target_job_attempt_id", "target_step_run_id"])
def test_authorisation_requires_explicit_uuid_arguments(field):
    case = make_case()
    assert_rejected(case, lambda: authorise(case, **{field: str(uuid4())}), TypeError, field)
    case.session.execute.assert_not_called()
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("method", ["get_action", "get_action_by_block", "create_action", "count_authorised_actions", "cancel_action"])
def test_ticket_scoped_operations_require_uuid(method):
    case = make_case()
    case.ticket_id = str(case.ticket_id)
    assert_rejected(case, calls(case)[method], TypeError, "ticket_id")
    case.session.execute.assert_not_called()
    case.session.scalar.assert_not_called()


@pytest.mark.parametrize("operation", ["create", "authorise", "cancel"])
def test_mutation_flush_failure_propagates(operation):
    case = make_case()
    if operation == "create":
        case.session.scalar.side_effect = [None, case.action.source_job_attempt_id]
    elif operation == "authorise":
        case.session.scalar.side_effect = [case.row, case.target_attempt, case.now]
    else:
        case.session.scalar.side_effect = [case.ticket_id, case.row, case.now]
    case.session.flush.side_effect = RuntimeError("injected flush failure")
    with pytest.raises(RuntimeError, match="injected flush failure"):
        {"create": create, "authorise": authorise, "cancel": cancel}[operation](case)
    case.session.flush.assert_called_once_with()
    # A mock cannot roll back staged values. The real caller must roll back.
    assert_caller_transaction(case)


def test_database_time_failure_propagates_before_authorisation():
    case = make_case()
    case.session.scalar.side_effect = [case.row, case.target_attempt,
                                       OperationalError("SELECT", {}, RuntimeError("clock failure"))]
    assert_rejected(case, lambda: authorise(case), OperationalError, "clock failure")
