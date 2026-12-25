"""RecoveryAction mapping and row constraints; no application DB required.

Compile the real model for PostgreSQL. Exercise the portable lifecycle CHECK
predicates using sqlite3 as an SQL expression evaluator (including SQL NULL
semantics), and compare with the Pydantic record contract. This is not a
PostgreSQL integration test: FK enforcement, partial indexes, regex and real
transaction/concurrency behaviour are verified in later integration tests.
"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint, Uuid
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from backend_core.db import models
from backend_core.db.base import Base
from backend_core.db.models.recovery_action import RecoveryAction
from backend_core.schemas.recovery_action import RecoveryActionData


TABLE = RecoveryAction.__table__
CHECKS = {constraint.name: constraint for constraint in TABLE.constraints
          if isinstance(constraint, CheckConstraint)}
PG = postgresql.dialect()
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


@pytest.fixture
def row():
    return dict(
        id=uuid4(), job_id=uuid4(), kind="step_retry", step_key="generate_quote",
        execution_block_id=uuid4(), source_job_attempt_id=uuid4(),
        source_step_run_id=uuid4(), target_job_attempt_id=None,
        target_step_run_id=None, created_at=NOW,
        not_before=NOW + timedelta(seconds=15), authorised_at=None,
        cancelled_at=None,
    )


def test_model_registered_and_exact_contract_columns():
    assert models.RecoveryAction is RecoveryAction
    assert "RecoveryAction" in models.__all__
    assert TABLE is Base.metadata.tables["neatjoy.recovery_actions"]
    assert set(TABLE.columns.keys()) == set(RecoveryActionData.model_fields)
    assert len(TABLE.columns) == 13
    assert list(TABLE.primary_key.columns.keys()) == ["id"]
    assert "gen_random_uuid()" in str(TABLE.c.id.server_default.arg)
    assert str(TABLE.c.created_at.server_default.arg) == "now()"


@pytest.mark.parametrize("name,kind,nullable", [
    ("id", Uuid, False), ("job_id", Uuid, False),
    ("kind", String, False), ("step_key", String, False),
    ("execution_block_id", Uuid, False),
    ("source_job_attempt_id", Uuid, False),
    ("source_step_run_id", Uuid, True),
    ("target_job_attempt_id", Uuid, True),
    ("target_step_run_id", Uuid, True),
    ("created_at", DateTime, False), ("not_before", DateTime, False),
    ("authorised_at", DateTime, True), ("cancelled_at", DateTime, True),
])
def test_column_mapping(name, kind, nullable):
    column = TABLE.c[name]
    assert isinstance(column.type, kind)
    assert column.nullable is nullable
    if kind is DateTime:
        assert column.type.timezone is True
    elif kind is Uuid:
        assert column.type.as_uuid is True
    elif kind is String:
        assert column.type.length == {"kind": 30, "step_key": 100}[name]


@pytest.mark.parametrize("name,target", [
    ("job_id", "neatjoy.jobs.id"),
    ("source_job_attempt_id", "neatjoy.job_attempts.id"),
    ("source_step_run_id", "neatjoy.step_runs.id"),
    ("target_job_attempt_id", "neatjoy.job_attempts.id"),
    ("target_step_run_id", "neatjoy.step_runs.id"),
])
def test_execution_foreign_keys(name, target):
    fk, = TABLE.c[name].foreign_keys
    assert fk.target_fullname == target
    assert fk.column is Base.metadata.tables[target.rsplit(".", 1)[0]].c.id
    assert fk.ondelete == "RESTRICT"


def test_block_id_is_a_logical_reference():
    assert not TABLE.c.execution_block_id.foreign_keys
    assert len(TABLE.foreign_keys) == 5


def test_unique_constraints():
    uniques = {c.name: list(c.columns.keys()) for c in TABLE.constraints
               if isinstance(c, UniqueConstraint)}
    assert uniques == {
        "uq_recovery_actions_execution_block_id": ["execution_block_id"],
        "uq_recovery_actions_target_job_attempt_id": ["target_job_attempt_id"],
        "uq_recovery_actions_target_step_run_id": ["target_step_run_id"],
    }
    # PostgreSQL's default unique semantics allow many pending/cancelled
    # actions with NULL targets, but forbid a shared non-NULL target.
    assert "NULLS NOT DISTINCT" not in str(CreateTable(TABLE).compile(dialect=PG))


@pytest.mark.parametrize("name,columns,predicate", [
    ("ix_recovery_actions_authorised_budget", ["job_id", "kind", "step_key"],
     "authorised_at IS NOT NULL"),
    ("ix_recovery_actions_pending_due", ["not_before"],
     "authorised_at IS NULL AND cancelled_at IS NULL"),
])
def test_partial_indexes(name, columns, predicate):
    index = next(i for i in TABLE.indexes if i.name == name)
    assert not index.unique
    assert list(index.columns.keys()) == columns
    assert str(index.dialect_options["postgresql"]["where"]) == predicate
    assert str(CreateIndex(index).compile(dialect=PG)) == (
        f"CREATE INDEX {name} ON neatjoy.recovery_actions "
        f"({', '.join(columns)}) WHERE {predicate}"
    )


def test_postgresql_ddl():
    ddl = str(CreateTable(TABLE).compile(dialect=PG))
    assert "CREATE TABLE neatjoy.recovery_actions" in ddl
    assert "kind VARCHAR(30) NOT NULL" in ddl
    assert "step_key VARCHAR(100) NOT NULL" in ddl
    assert "execution_block_id UUID NOT NULL" in ddl
    assert ddl.count("TIMESTAMP WITH TIME ZONE") == 4
    assert "updated_at" not in ddl
    assert set(CHECKS) == {f"ck_recovery_actions_{suffix}" for suffix in (
        "kind", "step_key", "schedule_time", "authorisation_time",
        "cancellation_time", "lifecycle", "source_scope", "target_scope",
        "distinct_attempts", "distinct_runs",
    )}
    assert "CHECK (kind IN ('job_reclaim', 'step_retry', 'reconciliation'))" in ddl
    assert "CHECK (step_key ~ '^[A-Za-z_][A-Za-z0-9_]*$')" in ddl
    for name in CHECKS:
        assert f"CONSTRAINT {name} CHECK (" in ddl


def rejected_checks(row):
    """Evaluate portable SQL CHECK predicates without rewriting them.

    SQLite is used only for boolean predicates with UUID/date values bound
    as canonical strings. SQL CHECK accepts NULL (unknown), so only a false
    predicate rejects a row. The PostgreSQL regex is tested by DDL compilation.
    All test datetimes are UTC, preserving chronological comparison as ISO text.
    """
    checks = {name: check for name, check in CHECKS.items()
              if name != "ck_recovery_actions_step_key"}
    predicates = ", ".join(f"({check.sqltext.compile(dialect=sqlite.dialect(), compile_kwargs={'literal_binds': True})})"
                           for check in checks.values())
    projection = ", ".join(f'? AS "{key}"' for key in row)
    values = [value.isoformat() if isinstance(value, datetime)
              else str(value) if isinstance(value, UUID) else value
              for value in row.values()]
    with closing(sqlite3.connect(":memory:")) as conn:
        results = conn.execute(f"SELECT {predicates} FROM (SELECT {projection})", values).fetchone()
    return {name for name, result in zip(checks, results) if result == 0}


@pytest.mark.parametrize("kind", ["job_reclaim", "step_retry", "reconciliation"])
@pytest.mark.parametrize("lifecycle", ["scheduled", "authorised", "cancelled", "both"])
@pytest.mark.parametrize("has_source_run", [False, True])
@pytest.mark.parametrize("has_target_attempt", [False, True])
@pytest.mark.parametrize("has_target_run", [False, True])
def test_lifecycle_reference_matrix(row, kind, lifecycle, has_source_run, has_target_attempt, has_target_run):
    """Exhaust nullable reference combinations, including cancelled rows."""
    authorised = lifecycle in ("authorised", "both")
    cancelled = lifecycle in ("cancelled", "both")
    row.update(
        kind=kind,
        source_step_run_id=uuid4() if has_source_run else None,
        target_job_attempt_id=uuid4() if has_target_attempt else None,
        target_step_run_id=uuid4() if has_target_run else None,
        authorised_at=row["not_before"] if authorised else None,
        cancelled_at=NOW if cancelled else None,
    )
    needs_run = kind != "job_reclaim"
    valid = (
        not (authorised and cancelled)
        and has_source_run == needs_run
        and (has_target_attempt and has_target_run == needs_run if authorised
             else not has_target_attempt and not has_target_run)
    )
    assert (not rejected_checks(row)) is valid
    if valid:
        action = RecoveryAction(**row)
        contract = RecoveryActionData.model_validate(action, from_attributes=True)
        assert contract.model_dump(mode="python") == row
    else:
        with pytest.raises(ValidationError):
            RecoveryActionData.model_validate(row)


@pytest.mark.parametrize("problem,check", [
    ("unknown_kind", "kind"), ("early_schedule", "schedule_time"),
    ("early_authorisation", "authorisation_time"), ("early_cancellation", "cancellation_time"),
    ("same_attempt", "distinct_attempts"), ("same_run", "distinct_runs"),
])
def test_invalid_scalar_and_identity_constraints(row, problem, check):
    if problem == "unknown_kind":
        row["kind"] = "unknown"
    elif problem == "early_schedule":
        row["not_before"] = NOW - timedelta(microseconds=1)
    elif problem == "early_cancellation":
        row["cancelled_at"] = NOW - timedelta(microseconds=1)
    else:
        row.update(authorised_at=row["not_before"], target_job_attempt_id=uuid4(), target_step_run_id=uuid4())
        if problem == "early_authorisation":
            row["authorised_at"] -= timedelta(microseconds=1)
        elif problem == "same_attempt":
            row["target_job_attempt_id"] = row["source_job_attempt_id"]
        else:
            row["target_step_run_id"] = row["source_step_run_id"]
    assert rejected_checks(row) == {f"ck_recovery_actions_{check}"}
    with pytest.raises(ValidationError):
        RecoveryActionData.model_validate(row)


def test_zero_delay_and_exact_due_time_allowed(row):
    row.update(not_before=NOW, authorised_at=NOW,
               target_job_attempt_id=uuid4(), target_step_run_id=uuid4())
    assert not rejected_checks(row)
    assert RecoveryActionData.model_validate(row).authorised_at == NOW
