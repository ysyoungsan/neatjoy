"""Post-migration PostgreSQL checks for the current schema.

Use the existing neatjoy_app / rollback-isolated db_session fixture.
These tests intentionally write directly to test-owned rows to exercise
PostgreSQL CHECK constraints rather than Pydantic or repository guards.
They do not test handler execution, lifecycle transitions or recovery.
"""

from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import JSON, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError

from backend_core.db import models
from backend_core.db.models.approval import Approval
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.schemas.recovery_resolution import RecoveryResolution
from backend_core.schemas.state import StateData

if __package__:
    from .test_step_run_integration import seeded_job
else:
    from test_step_run_integration import seeded_job


EXPECTED_CHECKS = {
    ("tickets", "ck_tickets_execution_block"),
    ("job_attempts", "ck_job_attempts_status"),
    ("job_attempts", "ck_job_attempts_status_ended_at"),
    ("job_attempts", "ck_job_attempts_error_json"),
    ("job_attempts", "ck_job_attempts_recovery_json"),
    ("step_runs", "ck_step_runs_status"),
    ("step_runs", "ck_step_runs_status_ended_at"),
    ("step_runs", "ck_step_runs_error_json"),
    ("step_runs", "ck_step_runs_outcome"),
    ("approvals", "ck_approvals_decision"),
    ("approvals", "ck_approvals_decision_decided_at"),
}

ERROR_DETAILS = {
    "code": "lease_expired",
    "message": "Execution lease expired before completion.",
}


RETIRED_MODELS = {
    "RecoveryAction": "neatjoy.recovery_actions",
    "GuestTicketAccess": "neatjoy.guest_ticket_access",
    "Session": "neatjoy.sessions",
}


@pytest.mark.parametrize("model,table", RETIRED_MODELS.items())
def test_retired_models_absent_from_registry(model, table):
    assert model not in models.__all__
    assert not hasattr(models, model)
    assert table not in models.Base.metadata.tables


@pytest.mark.parametrize("table", RETIRED_MODELS.values())
def test_retired_tables_absent_from_postgresql(db_session, table):
    with db_session.begin():
        assert db_session.scalar(text("SELECT to_regclass(:table)"), {"table": table}) is None


def test_customer_auth_user_id_is_required_postgresql(db_session):
    with pytest.raises(IntegrityError) as error, db_session.begin():
        db_session.add(models.Customer(name="Test", email=f"{uuid4()}@example.test"))
    assert error.value.orig.sqlstate == "23502"
    assert error.value.orig.diag.column_name == "auth_user_id"


def test_customer_auth_user_id_is_unique_postgresql(db_session):
    auth_user_id = uuid4()
    with pytest.raises(IntegrityError) as error, db_session.begin():
        db_session.add_all([
            models.Customer(auth_user_id=auth_user_id, name="First", email=f"{uuid4()}@example.test"),
            models.Customer(auth_user_id=auth_user_id, name="Second", email=f"{uuid4()}@example.test"),
        ])
    assert error.value.orig.diag.constraint_name == "uq_customers_auth_user_id"


def test_guest_session_and_conversation_ownership_postgresql(db_session):
    with db_session.begin():
        schema = inspect(db_session.connection())
        columns = schema.get_columns("guest_sessions", schema="neatjoy")
        names = {column["name"] for column in columns}
        assert names == set(models.GuestSession.__table__.columns.keys())
        assert names.isdisjoint({"session_type", "customer_id"})

        foreign_keys = schema.get_foreign_keys("conversations", schema="neatjoy")
        guest_key = next(key for key in foreign_keys if key["constrained_columns"] == ["guest_session_id"])
        assert guest_key["referred_schema"] == "neatjoy"
        assert guest_key["referred_table"] == "guest_sessions"
        assert guest_key["referred_columns"] == ["id"]
        assert guest_key["options"]["ondelete"] == "RESTRICT"


# Check the actual installed constraints, not the ORM metadata alone.
def test_execution_constraint_catalog_postgresql(db_session):
    with db_session.begin():
        assert db_session.scalar(text("SELECT current_user")) == "neatjoy_app"
        rows = db_session.execute(text("""
            SELECT r.relname AS table_name,
                   c.conname AS constraint_name,
                   c.convalidated AS validated
            FROM pg_catalog.pg_constraint AS c
            JOIN pg_catalog.pg_class AS r ON r.oid = c.conrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = r.relnamespace
            WHERE n.nspname = 'neatjoy'
              AND c.contype = 'c'
              AND r.relname IN ('job_attempts', 'step_runs', 'approvals', 'tickets')
        """)).mappings().all()

    installed = {
        (row["table_name"], row["constraint_name"]): row["validated"]
        for row in rows
    }
    assert ("job_attempts", "ck_job_attempts_purpose") not in installed
    assert EXPECTED_CHECKS <= installed.keys(), (
        f"Missing checks: {sorted(EXPECTED_CHECKS - installed.keys())}"
    )
    assert all(installed[key] for key in EXPECTED_CHECKS), (
        "All execution checks must be validated"
    )


# Read-only audit: the CHECK migration does not rewrite State.data.
# The application role may only see a subset of rows because of RLS.
def test_visible_state_contract_postgresql(db_session):
    table = State.__table__
    problems = []
    with db_session.begin():
        rows = db_session.execute(
            select(table.c.id, table.c.ticket_id, table.c.data)
        ).mappings()
        for row in rows:
            try:
                progress = StateData.model_validate(row["data"])
            except ValidationError as exc:
                # Report identifiers and schema paths/types, never raw data.
                details = [
                    (error["loc"], error["type"])
                    for error in exc.errors(
                        include_url=False,
                        include_context=False,
                        include_input=False,
                    )
                ]
                problems.append(f"State {row['id']}: {details}")
                continue
            if progress.ticket.id != row["ticket_id"]:
                problems.append(f"State {row['id']}: Ticket ID mismatch")
            if progress.ticket.status == "open" and any(
                job.status != "idle" for job in progress.jobs
            ):
                problems.append(
                    f"State {row['id']}: open Ticket contains started Jobs"
                )
    if problems:
        pytest.fail(
            f"{len(problems)} State compatibility issue(s); "
            "review existing records before starting the Worker.\n"
            + "\n".join(problems[:20]),
            pytrace=False,
        )


@pytest.fixture
def constraint_step_run_id(db_session, seeded_job):
    """Create a valid running execution record for database-only checks."""
    run_id = uuid4()
    with db_session.begin():
        now = db_session.scalar(select(func.clock_timestamp()))
        db_session.add(StepRun(
            id=run_id,
            job_attempt_id=seeded_job.attempt_id,
            step_key=seeded_job.workflow.steps[0].key,
            operation_key=f"{seeded_job.job_id}:{seeded_job.workflow.steps[0].key}",
            status="running",
            outcome=None,
            started_at=now,
            ended_at=None,
            error_json=None,
        ))
        db_session.flush()
    return run_id


@pytest.fixture
def constraint_approval_id(db_session, seeded_job, constraint_step_run_id):
    """Create a pending Approval without invoking business handlers.

    The current Approval model uses a polymorphic target_type/target_id
    pair without a target foreign key. The target UUID is synthetic;
    these tests check decision/timestamp constraints, not Quote existence.
    """
    approval_id = uuid4()
    with db_session.begin():
        now = db_session.scalar(select(func.clock_timestamp()))
        db_session.add(Approval(
            id=approval_id,
            ticket_id=seeded_job.ticket_id,
            requested_by_step_run_id=constraint_step_run_id,
            target_type="Quote",
            target_id=uuid4(),
            decision_maker="customer",
            decision="pending",
            requested_at=now,
            decided_at=None,
            expires_at=None,
        ))
        db_session.flush()
    return approval_id


@pytest.fixture(params=[JobAttempt, StepRun], ids=["job_attempts", "step_runs"])
def execution_record(request, seeded_job):
    model = request.param
    record_id = (
        seeded_job.attempt_id if model is JobAttempt
        else request.getfixturevalue("constraint_step_run_id")
    )
    return model.__table__, record_id


def _read_record(session, table, record_id):
    with session.begin():
        return deepcopy(dict(session.execute(
            select(table).where(table.c.id == record_id)
        ).mappings().one()))


def _update_record(session, table, record_id, values):
    # RETURNING ensures a real row was updated (not silently hidden by RLS).
    updated_id = session.execute(
        update(table)
        .where(table.c.id == record_id)
        .values(**values)
        .returning(table.c.id)
    ).scalar_one()
    assert updated_id == record_id


def _accept_update(session, table, record_id, values):
    with session.begin():
        _update_record(session, table, record_id, values)
    return _read_record(session, table, record_id)


def _reject_update(session, table, record_id, values, constraint):
    before = _read_record(session, table, record_id)
    # The exception must leave the savepoint context before we query again.
    with pytest.raises(IntegrityError) as captured:
        with session.begin():
            _update_record(session, table, record_id, values)

    original = captured.value.orig
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    assert sqlstate == "23514", "Expected PostgreSQL check_violation"
    assert original.diag.constraint_name == constraint
    assert not session.in_transaction()
    assert _read_record(session, table, record_id) == before


def _execution_values(status, error_json=None):
    return {
        "status": status,
        "ended_at": None if status == "running" else func.clock_timestamp(),
        "error_json": error_json,
    }


@pytest.mark.parametrize(
    "status,error_json",
    [
        ("running", None),
        ("completed", None),
        ("yielded", None),
        ("failed", None),
        ("failed", ERROR_DETAILS),
    ],
    ids=["running", "completed", "yielded", "failed_no_error", "failed_with_error"],
)
def test_execution_status_accepted_postgresql(db_session, execution_record, status, error_json):
    table, record_id = execution_record
    saved = _accept_update(db_session, table, record_id, _execution_values(status, error_json))
    assert saved["status"] == status
    assert (saved["ended_at"] is None) == (status == "running")
    if saved["ended_at"] is not None:
        assert saved["ended_at"] >= saved["started_at"]
    assert saved["error_json"] == error_json


@pytest.mark.parametrize("status", ["interrupted", "waiting"])
def test_execution_status_invalid_postgresql(db_session, execution_record, status):
    table, record_id = execution_record
    # Valid end time isolates the status CHECK.
    _reject_update(db_session, table, record_id, _execution_values(status),
                   f"ck_{table.name}_status")


@pytest.mark.parametrize("status", ["running", "completed", "yielded", "failed"])
def test_execution_ended_at_invalid_postgresql(db_session, execution_record, status):
    table, record_id = execution_record
    values = _execution_values(status)
    values["ended_at"] = func.clock_timestamp() if status == "running" else None
    _reject_update(db_session, table, record_id, values,
                   f"ck_{table.name}_status_ended_at")


@pytest.mark.parametrize(
    "status,error_json",
    [
        ("running", ERROR_DETAILS),
        ("completed", ERROR_DETAILS),
        ("yielded", ERROR_DETAILS),
        ("failed", ["not an object"]),
        ("failed", "not an object"),
        ("failed", 123),
        ("failed", JSON.NULL),
    ],
    ids=["running", "completed", "yielded", "array", "string", "number", "json_null"],
)
def test_execution_error_json_invalid_postgresql(db_session, execution_record, status, error_json):
    table, record_id = execution_record
    _reject_update(db_session, table, record_id, _execution_values(status, error_json),
                   f"ck_{table.name}_error_json")


@pytest.mark.parametrize("decision", [
    "expired_ownership_released", "step_retry_allowed", "confirmed_completed",
])
def test_job_attempt_recovery_preserves_failure_postgresql(db_session, seeded_job, decision):
    table = JobAttempt.__table__
    attempt_id = seeded_job.attempt_id
    failed = _accept_update(db_session, table, attempt_id, _execution_values("failed", ERROR_DETAILS))
    assert failed["recovery_json"] is None
    resolution = RecoveryResolution(
        resolution=decision,
        resolved_at=failed["ended_at"],
        resolved_by="system",
        source_step_run_id=None if decision == "expired_ownership_released" else uuid4(),
        reconciliation_ticket_id=uuid4() if decision == "confirmed_completed" else None,
    )
    payload = resolution.model_dump(mode="json")
    saved = _accept_update(db_session, table, attempt_id, {"recovery_json": payload})
    assert saved["recovery_json"] == payload
    assert RecoveryResolution.model_validate(saved["recovery_json"]) == resolution
    for field in ("status", "ended_at", "error_json"):
        assert saved[field] == failed[field]


@pytest.mark.parametrize(
    "status,value",
    [
        ("running", {}),
        ("completed", {}),
        ("yielded", {}),
        ("failed", []),
        ("failed", "invalid"),
        ("failed", 42),
        ("failed", True),
        ("failed", JSON.NULL),
    ],
    ids=["running", "completed", "yielded", "array", "string", "number", "boolean", "json_null"],
)
def test_job_attempt_recovery_json_invalid_postgresql(db_session, seeded_job, status, value):
    values = {**_execution_values(status), "recovery_json": value}
    _reject_update(db_session, JobAttempt.__table__, seeded_job.attempt_id, values,
                   "ck_job_attempts_recovery_json")


@pytest.mark.parametrize("outcome", ["approved", "declined"])
def test_step_run_completed_outcome_postgresql(db_session, constraint_step_run_id, outcome):
    values = _execution_values("completed")
    values["outcome"] = outcome
    saved = _accept_update(db_session, StepRun.__table__, constraint_step_run_id, values)
    assert saved["status"] == "completed"
    assert saved["outcome"] == outcome
    assert saved["ended_at"] is not None


@pytest.mark.parametrize("status", ["running", "yielded", "failed"])
def test_step_run_outcome_invalid_postgresql(db_session, constraint_step_run_id, status):
    values = _execution_values(status)
    values["outcome"] = "declined"
    _reject_update(db_session, StepRun.__table__, constraint_step_run_id, values,
                   "ck_step_runs_outcome")


def _approval_values(decision):
    return {
        "decision": decision,
        "decided_at": None if decision == "pending" else func.clock_timestamp(),
    }


@pytest.mark.parametrize("decision", ["pending", "approved", "declined"])
def test_approval_decision_accepted_postgresql(db_session, constraint_approval_id, decision):
    saved = _accept_update(db_session, Approval.__table__, constraint_approval_id,
                           _approval_values(decision))
    assert saved["decision"] == decision
    assert (saved["decided_at"] is None) == (decision == "pending")
    if saved["decided_at"] is not None:
        assert saved["decided_at"] >= saved["requested_at"]


@pytest.mark.parametrize("decision", ["rejected", "unknown"])
def test_approval_decision_invalid_postgresql(db_session, constraint_approval_id, decision):
    _reject_update(db_session, Approval.__table__, constraint_approval_id,
                   _approval_values(decision), "ck_approvals_decision")


@pytest.mark.parametrize("decision", ["pending", "approved", "declined"])
def test_approval_decided_at_invalid_postgresql(db_session, constraint_approval_id, decision):
    values = _approval_values(decision)
    values["decided_at"] = func.clock_timestamp() if decision == "pending" else None
    _reject_update(db_session, Approval.__table__, constraint_approval_id, values,
                   "ck_approvals_decision_decided_at")


# Ticket execution block column/constraint installed by c4a91b7e2d53.

def test_execution_block_column_catalog_postgresql(db_session):
    with db_session.begin():
        row = db_session.execute(text("""
            SELECT udt_name, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'neatjoy' AND table_name = 'tickets'
              AND column_name = 'execution_block'
        """)).one()
        assert tuple(row) == ("jsonb", "YES", None)


@pytest.mark.parametrize("value", [None, {}, {"policy": "manual"}],
                         ids=["sql_null", "empty_object", "incomplete_object"])
def test_execution_block_json_accepted_postgresql(db_session, seeded_job, value):
    table = Ticket.__table__
    # Establish a non-null object first so the NULL case tests actual clearing.
    _accept_update(db_session, table, seeded_job.ticket_id, {"execution_block": {"fixture": True}})
    saved = _accept_update(db_session, table, seeded_job.ticket_id, {"execution_block": value})
    assert saved["execution_block"] == value
    with db_session.begin():
        row = db_session.execute(select(
            table.c.execution_block.is_(None), func.jsonb_typeof(table.c.execution_block),
        ).where(table.c.id == seeded_job.ticket_id)).one()
        assert tuple(row) == ((True, None) if value is None else (False, "object"))


@pytest.mark.parametrize("value", [JSON.NULL, [], "invalid", 42, True],
                         ids=["json_null", "array", "string", "number", "boolean"])
def test_execution_block_json_rejected_postgresql(db_session, seeded_job, value):
    table = Ticket.__table__
    _accept_update(db_session, table, seeded_job.ticket_id, {"execution_block": {"fixture": True}})
    _reject_update(db_session, table, seeded_job.ticket_id, {"execution_block": value},
                   "ck_tickets_execution_block")


def test_job_attempt_has_no_purpose_postgresql(db_session):
    table = JobAttempt.__table__
    assert "purpose" not in table.c
    assert "ck_job_attempts_purpose" not in {c.name for c in table.constraints}
    with db_session.begin():
        assert db_session.scalar(text("""
            SELECT NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'neatjoy' AND table_name = 'job_attempts'
                  AND column_name = 'purpose'
            )
        """))
