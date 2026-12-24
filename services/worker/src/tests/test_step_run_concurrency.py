"""Real PostgreSQL concurrency tests for StepRunRepository.

Reuses postgres_engine from tests/conftest.py, NOT db_session.
These tests commit unique local test records and delete only those records
in a finally block using the separate migration-role connection.
All seeding and repository execution use neatjoy_app.
Run with the local Worker and API stopped.

Opt in: NEATJOY_RUN_CONCURRENCY_TESTS=1
"""

import os
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.step_run import StepRunRepository
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import WorkflowDefinition
from flows.job_flow import JobFlow


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Committed local test data requires explicit opt-in",
)


# Reusable concurrency fixture. The seed constructors match the existing
# PostgreSQL integration tests, which use rollback-isolated seed data.

@dataclass(frozen=True)
class CommittedJob:
    suffix: str
    workflow_id: UUID
    ticket_type_id: UUID
    ticket_id: UUID
    job_id: UUID
    state_id: UUID
    attempt_id: UUID
    lease_token: UUID
    workflow: WorkflowDefinition
    initial_state: StateData


def _new_job() -> CommittedJob:
    suffix = uuid4().hex
    ticket_type_key = f"pytest_lock_b_{suffix}"
    workflow_id = uuid4()
    ticket_type_id = uuid4()
    ticket_id = uuid4()
    job_id = uuid4()

    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "validate_request",
                "type": "function",
                "handler": "validate_request",
                "outputs": [
                    {
                        "key": "validation_result",
                        "type": "value",
                        "required": True,
                    },
                ],
                "transitions": {
                    "valid": "generate_quote",
                    "unsupported_service": "$declined",
                },
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    })

    initial_state = StateData.model_validate({
        "ticket": {
            "id": str(ticket_id),
            "type": ticket_type_key,
            "status": "in_progress",
        },
        "jobs": [
            {
                "id": str(job_id),
                "workflow_id": str(workflow_id),
                "job_context_id": None,
                "status": "running",
                "steps": [
                    {"key": step.key, "status": "idle"}
                    for step in workflow.steps
                ],
            },
        ],
        "outputs": {},
    })

    return CommittedJob(
        suffix=suffix,
        workflow_id=workflow_id,
        ticket_type_id=ticket_type_id,
        ticket_id=ticket_id,
        job_id=job_id,
        state_id=uuid4(),
        attempt_id=uuid4(),
        lease_token=uuid4(),
        workflow=workflow,
        initial_state=initial_state,
    )


def _configure_transaction(session: Session) -> None:
    # Set isolation before the first query. Keep blocking tests bounded.
    session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    session.execute(text("SET LOCAL lock_timeout = '1s'"))
    session.execute(text("SET LOCAL statement_timeout = '15s'"))


def _check_cleanup_permissions(session: Session) -> None:
    # Only check tables this fixture writes. No GRANT or schema changes.
    # RLS can hide rows from DELETE even when a table grant exists, so
    # reject active RLS for this committed-data fixture on the shared DB.
    for model in (StepRun, State, JobAttempt, Job, Ticket, TicketType, Workflow):
        table_name = model.__table__.fullname
        can_select, can_delete, rls_active = session.execute(
            text("""
                SELECT
                    has_table_privilege(
                        current_user, CAST(:table_name AS regclass), 'SELECT'
                    ),
                    has_table_privilege(
                        current_user, CAST(:table_name AS regclass), 'DELETE'
                    ),
                    row_security_active(CAST(:table_name AS regclass))
            """),
            {"table_name": table_name},
        ).one()

        if not can_select or not can_delete or rls_active:
            pytest.fail(
                f"Cannot guarantee cleanup of {table_name}: "
                f"SELECT={can_select}, DELETE={can_delete}, active RLS={rls_active}. "
                "No seed records have been inserted. "
                "Use an isolated test database or an authorised cleanup "
                "connection; do not expand production permissions for tests."
            )


def _seed_job(session: Session, case: CommittedJob) -> None:
    session.add(Workflow(
        id=case.workflow_id,
        key=f"pytest_lock_w_{case.suffix}",
        name="Concurrency test workflow",
        version=1,
        definition=case.workflow.model_dump(mode="json", exclude_none=True),
        is_active=False,
    ))
    session.flush()

    session.add(TicketType(
        id=case.ticket_type_id,
        key=case.initial_state.ticket.type,
        name="Concurrency test ticket type",
        version=1,
        job_plan={
            "jobs": [
                {
                    "name": "Prepare quote",
                    "workflow_id": str(case.workflow_id),
                },
            ],
        },
        is_active=False,
    ))
    session.flush()

    session.add(Ticket(
        id=case.ticket_id,
        ticket_type_id=case.ticket_type_id,
        customer_property_id=None,
        request_key=f"pytest_lock:{case.suffix}",
        request_json={"bathrooms": 2},
    ))
    session.flush()

    session.add(Job(
        id=case.job_id,
        ticket_id=case.ticket_id,
        workflow_id=case.workflow_id,
        name="Prepare quote",
        creation_key="plan:0",
    ))
    session.flush()

    session.add(State(
        id=case.state_id,
        ticket_id=case.ticket_id,
        data=case.initial_state.model_dump(mode="json"),
        version=1,
    ))

    now = session.scalar(select(func.clock_timestamp()))
    attempt_data = {
        "id": case.attempt_id,
        "job_id": case.job_id,
        "attempt_no": 1,
        "status": "running",
        "started_at": now,
        "ended_at": None,
        "lease_token": case.lease_token,
        "lease_expires_at": now + timedelta(minutes=5),
        "error_json": None,
    }

    worker_column = JobAttempt.__table__.columns.get("worker_id")
    if worker_column is not None:
        attempt_data["worker_id"] = (
            uuid4()
            if worker_column.type.python_type is UUID
            else f"pytest-{case.suffix}"
        )

    session.add(JobAttempt(**attempt_data))
    session.flush()


def _delete_job(session: Session, case: CommittedJob) -> None:
    # These tests only start Steps; they never create JobOutputs.
    # Delete in FK dependency order, using only fixture-generated IDs.
    predicates = (
        (StepRun, StepRun.job_attempt_id == case.attempt_id),
        (State, State.id == case.state_id),
        (JobAttempt, JobAttempt.id == case.attempt_id),
        (Job, Job.id == case.job_id),
        (Ticket, Ticket.id == case.ticket_id),
        (TicketType, TicketType.id == case.ticket_type_id),
        (Workflow, Workflow.id == case.workflow_id),
    )
    for model, predicate in predicates:
        session.execute(delete(model).where(predicate))

    # Confirm no test-owned records remain visible in the transaction.
    for model, predicate in predicates:
        assert session.scalar(
            select(func.count()).select_from(model).where(predicate)
        ) == 0, f"Cleanup failed for {model.__tablename__}"


@pytest.fixture
def committed_jobs(postgres_engine, concurrency_cleanup_engine):
    """Two independent, committed Tickets, visible to both test sessions."""
    url = postgres_engine.url
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "localhost")
        or url.port != 55322
        or url.database != "postgres"
        or url.username != "neatjoy_app"
    ):
        pytest.fail("Expected the local NeatJoy PostgreSQL app connection")

    # Preflight both roles before inserting any committed test records.
    with Session(postgres_engine) as session, session.begin():
        _configure_transaction(session)
        role, login, database = session.execute(
            text("SELECT current_user, session_user, current_database()")
        ).one()
        assert role == login == "neatjoy_app"
        assert database == "postgres"

    with Session(concurrency_cleanup_engine) as session, session.begin():
        _configure_transaction(session)
        role, login, database = session.execute(
            text("SELECT current_user, session_user, current_database()")
        ).one()
        assert role == login == "neatjoy_migrator"
        assert database == "postgres"
        _check_cleanup_permissions(session)

    cases = (_new_job(), _new_job())

    # UUIDs and prefixes make any interrupted run easy to identify.
    # Run with pytest -s to see the identifiers immediately.
    for case in cases:
        print(
            f"Concurrency fixture: {case.suffix}, "
            f"ticket_id={case.ticket_id}",
            flush=True,
        )

    try:
        with Session(postgres_engine) as session, session.begin():
            _configure_transaction(session)
            for case in cases:
                _seed_job(session, case)
        # Real commit: both independent sessions can now see the seeds.
        yield cases
    finally:
        # Test sessions have been closed before pytest tears down this
        # fixture. Cleanup uses a fresh transaction under the table owner.
        with Session(concurrency_cleanup_engine) as session, session.begin():
            _configure_transaction(session)
            for case in reversed(cases):
                _delete_job(session, case)
        # Verify cleanup after commit without application RLS hiding rows.
        with Session(concurrency_cleanup_engine) as session, session.begin():
            _configure_transaction(session)
            for case in cases:
                assert session.get(Ticket, case.ticket_id) is None
                assert session.get(State, case.state_id) is None
                assert session.get(Job, case.job_id) is None
                assert session.get(JobAttempt, case.attempt_id) is None
                assert session.get(TicketType, case.ticket_type_id) is None
                assert session.get(Workflow, case.workflow_id) is None
                assert session.scalar(
                    select(func.count()).select_from(StepRun).where(
                        StepRun.job_attempt_id == case.attempt_id
                    )
                ) == 0


def _start(session: Session, case: CommittedJob, version: int = 1):
    flow = JobFlow()

    def select_ready_step(workflow, job):
        decision = flow.determine_eligible_step(workflow, job)
        if decision.status == "ready" and decision.step is not None:
            return decision.step.key
        return None

    return StepRunRepository(session).start_step_run(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=case.lease_token,
        expected_state_version=version,
        step=case.workflow.steps[0],
        select_ready_step=select_ready_step,
    )


def _lock_state_nowait(session: Session, case: CommittedJob) -> UUID:
    return session.scalar(
        select(State.id)
        .where(State.id == case.state_id)
        .with_for_update(nowait=True)
    )


def _assert_lock_not_available(error: DBAPIError) -> None:
    # PostgreSQL lock_not_available: used for both NOWAIT and lock_timeout.
    sqlstate = getattr(error.orig, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(error.orig, "pgcode", None)
    assert sqlstate == "55P03", f"Unexpected SQLSTATE: {sqlstate}"


def _assert_saved(
    session: Session,
    case: CommittedJob,
    *,
    step_run_id: UUID | None = None,
) -> None:
    state = session.get(State, case.state_id, populate_existing=True)
    assert state is not None
    saved = StateData.model_validate(state.data)
    runs = session.scalars(
        select(StepRun).where(StepRun.job_attempt_id == case.attempt_id)
    ).all()

    if step_run_id is None:
        assert state.version == 1
        assert saved == case.initial_state
        assert runs == []
        return

    assert state.version == 2
    assert saved.ticket == case.initial_state.ticket
    assert saved.ticket.status == "in_progress"
    assert saved.ticket.closure_reason is None
    assert saved.outputs == case.initial_state.outputs
    job = saved.jobs[0]
    assert job.id == case.job_id
    assert job.status == "running"
    assert job.outcome is None
    assert job.steps[0].status == "running"
    assert job.steps[0].step_run_id == step_run_id
    assert job.steps[0].outcome is None
    assert job.steps[1:] == case.initial_state.jobs[0].steps[1:]
    assert len(runs) == 1
    assert runs[0].id == step_run_id
    assert runs[0].job_attempt_id == case.attempt_id
    assert runs[0].step_key == case.workflow.steps[0].key
    assert runs[0].operation_key == f"{case.job_id}:{case.workflow.steps[0].key}"
    assert runs[0].status == "running"
    assert runs[0].ended_at is None


# Test 1: Verify the repository acquires a real State row lock.

def test_state_row_lock_postgresql(postgres_engine, committed_jobs):
    first, second = committed_jobs

    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        with worker_a.begin():
            _configure_transaction(worker_a)
            pid_a = worker_a.scalar(select(func.pg_backend_pid()))
            started_a = _start(worker_a, first)
            assert started_a.state_version == 2

            # Worker B uses a distinct live database connection.
            # Ordinary reads remain possible and see committed State v1.
            with worker_b.begin():
                _configure_transaction(worker_b)
                pid_b = worker_b.scalar(select(func.pg_backend_pid()))
                assert pid_a != pid_b
                _assert_saved(worker_b, first)

            # Test the State row directly, not just the Ticket lock.
            # NOWAIT must fail while Worker A holds the transaction open.
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _lock_state_nowait(worker_b, first)
            _assert_lock_not_available(blocked.value)

            # A different Ticket can still start a Step while A is locked.
            with worker_b.begin():
                _configure_transaction(worker_b)
                started_b = _start(worker_b, second)
                assert started_b.state_version == 2

        # Both transactions have now committed successfully.
        with worker_b.begin():
            _configure_transaction(worker_b)
            _assert_saved(worker_b, first, step_run_id=started_a.step_run_id)
            _assert_saved(worker_b, second, step_run_id=started_b.step_run_id)


# Test 2: Two repository calls cannot start the same Step concurrently.

def test_concurrent_state_lock_postgresql(postgres_engine, committed_jobs):
    case, _ = committed_jobs

    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        with worker_a.begin():
            _configure_transaction(worker_a)
            started = _start(worker_a, case)

            # Same lease and snapshot deliberately isolate concurrency
            # from invalid-token errors. B waits at most one second for
            # the repository's first conflicting row lock (Ticket/State).
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _start(worker_b, case, version=1)
            _assert_lock_not_available(blocked.value)

        # A committed v2. A retry with B's old snapshot must be rejected.
        with pytest.raises(ValueError, match="State version mismatch"):
            with worker_b.begin():
                _configure_transaction(worker_b)
                _start(worker_b, case, version=1)

        # Reloading the latest version still cannot start a running Step.
        with pytest.raises(ValueError, match="Step is not eligible|Step is not idle"):
            with worker_b.begin():
                _configure_transaction(worker_b)
                _start(worker_b, case, version=2)

        with worker_b.begin():
            _configure_transaction(worker_b)
            _assert_saved(worker_b, case, step_run_id=started.step_run_id)


# Test 3: Row locks are released after both commit and rollback.

@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_state_lock_released_postgresql(postgres_engine, committed_jobs, release):
    case, _ = committed_jobs

    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        transaction = worker_a.begin()
        try:
            _configure_transaction(worker_a)
            started = _start(worker_a, case)

            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()

        # B can now acquire the exact same State row lock without waiting.
        with worker_b.begin():
            _configure_transaction(worker_b)
            assert _lock_state_nowait(worker_b, case) == case.state_id
            _assert_saved(
                worker_b,
                case,
                step_run_id=started.step_run_id if release == "commit" else None,
            )

        # In the rollback case, there is no persisted StepRun, so the
        # original valid attempt can start the Step again. This is not a
        # handler replay or recovery test; no handler has been executed.
        if release == "rollback":
            with worker_b.begin():
                _configure_transaction(worker_b)
                restarted = _start(worker_b, case)
                assert restarted.state_version == 2
                assert restarted.step_run_id != started.step_run_id

            with worker_b.begin():
                _configure_transaction(worker_b)
                _assert_saved(worker_b, case, step_run_id=restarted.step_run_id)


# ExecutionBlock concurrency checks. Use the same committed fixtures, app
# role, bounded lock timeouts and migrator-only cleanup as the original tests.
# No business effects or JobOutputs are created by these tests.


def _test_block(session: Session, message="Synthetic concurrency test block."):
    return ExecutionBlock(
        id=uuid4(),
        error=ErrorData(code="invalid_state", message=message),
        policy="manual",
        created_at=session.scalar(select(func.clock_timestamp())),
    )


@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_execution_block_set_serialises_start_postgresql(postgres_engine, committed_jobs, release):
    case, unrelated = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        a_repo, b_repo = ExecutionBlockRepository(worker_a), ExecutionBlockRepository(worker_b)
        transaction = worker_a.begin()
        try:
            _configure_transaction(worker_a)
            pid_a = worker_a.scalar(select(func.pg_backend_pid()))
            block = a_repo.set_execution_block(case.ticket_id, _test_block(worker_a))
            # An ordinary discovery read sees only the committed snapshot.
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert worker_b.scalar(select(func.pg_backend_pid())) != pid_a
                assert b_repo.get_execution_block(case.ticket_id) is None
                _assert_saved(worker_b, case)
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _start(worker_b, case)
            _assert_lock_not_available(blocked.value)
            # The lock is Ticket-local, not a global execution lock.
            with worker_b.begin():
                _configure_transaction(worker_b)
                other_started = _start(worker_b, unrelated)
                assert other_started.state_version == 2
            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()

        if release == "commit":
            with pytest.raises(ValueError, match="Ticket execution is blocked"):
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _start(worker_b, case)
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert b_repo.get_execution_block(case.ticket_id, for_update=True) == block
                _assert_saved(worker_b, case)
                b_repo.clear_execution_block(case.ticket_id, block)
        else:
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert b_repo.get_execution_block(case.ticket_id) is None
                _assert_saved(worker_b, case)
        with worker_b.begin():
            _configure_transaction(worker_b)
            started = _start(worker_b, case)
        with worker_b.begin():
            _configure_transaction(worker_b)
            _assert_saved(worker_b, case, step_run_id=started.step_run_id)
            _assert_saved(worker_b, unrelated, step_run_id=other_started.step_run_id)


def test_execution_block_conflicting_set_postgresql(postgres_engine, committed_jobs):
    case, _ = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        a_repo, b_repo = ExecutionBlockRepository(worker_a), ExecutionBlockRepository(worker_b)
        with worker_a.begin():
            _configure_transaction(worker_a)
            block = a_repo.set_execution_block(case.ticket_id, _test_block(worker_a))
            contender = block.model_copy(update={
                "id": uuid4(),
                "error": ErrorData(code="lease_expired", message="Different block."),
            })
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    b_repo.set_execution_block(case.ticket_id, contender)
            _assert_lock_not_available(blocked.value)
        with pytest.raises(ValueError, match="Ticket already has an execution block"):
            with worker_b.begin():
                _configure_transaction(worker_b)
                b_repo.set_execution_block(case.ticket_id, contender)
        with worker_b.begin():
            _configure_transaction(worker_b)
            assert b_repo.get_execution_block(case.ticket_id) == block
            _assert_saved(worker_b, case)


@pytest.mark.parametrize("release", ["commit", "rollback"])
def test_execution_block_clear_serialises_start_postgresql(postgres_engine, committed_jobs, release):
    case, _ = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        a_repo, b_repo = ExecutionBlockRepository(worker_a), ExecutionBlockRepository(worker_b)
        with worker_a.begin():
            _configure_transaction(worker_a)
            block = a_repo.set_execution_block(case.ticket_id, _test_block(worker_a))
        transaction = worker_a.begin()
        try:
            _configure_transaction(worker_a)
            a_repo.clear_execution_block(case.ticket_id, block)
            assert a_repo.get_execution_block(case.ticket_id) is None
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert b_repo.get_execution_block(case.ticket_id) == block
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _start(worker_b, case)
            _assert_lock_not_available(blocked.value)
            if release == "commit":
                transaction.commit()
            else:
                transaction.rollback()
        finally:
            if transaction.is_active:
                transaction.rollback()

        if release == "rollback":
            with pytest.raises(ValueError, match="Ticket execution is blocked"):
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    _start(worker_b, case)
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert b_repo.get_execution_block(case.ticket_id) == block
                _assert_saved(worker_b, case)
        else:
            with worker_b.begin():
                _configure_transaction(worker_b)
                assert b_repo.get_execution_block(case.ticket_id) is None
                started = _start(worker_b, case)
            with worker_b.begin():
                _configure_transaction(worker_b)
                _assert_saved(worker_b, case, step_run_id=started.step_run_id)


def test_execution_block_stale_clear_postgresql(postgres_engine, committed_jobs):
    case, _ = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        a_repo, b_repo = ExecutionBlockRepository(worker_a), ExecutionBlockRepository(worker_b)
        with worker_a.begin():
            _configure_transaction(worker_a)
            old = a_repo.set_execution_block(case.ticket_id, _test_block(worker_a))

        # Keep an actual stale Ticket instance in B's identity map while A
        # commits a different block generation with otherwise identical data.
        # READ COMMITTED permits a fresh locked read.
        with pytest.raises(ValueError, match="Ticket execution block has changed"):
            with worker_b.begin():
                _configure_transaction(worker_b)
                cached = worker_b.get(Ticket, case.ticket_id)
                assert cached is not None
                expected = b_repo.get_execution_block(case.ticket_id)
                assert expected == old
                with worker_a.begin():
                    _configure_transaction(worker_a)
                    a_repo.clear_execution_block(case.ticket_id, old)
                    replacement = a_repo.set_execution_block(case.ticket_id, old.model_copy(
                        update={"id": uuid4()},
                    ))
                assert cached.execution_block == old.model_dump(mode="json")
                b_repo.clear_execution_block(case.ticket_id, expected)
        with worker_b.begin():
            _configure_transaction(worker_b)
            assert b_repo.get_execution_block(case.ticket_id) == replacement
            _assert_saved(worker_b, case)


def test_execution_block_set_waits_for_normal_start_postgresql(postgres_engine, committed_jobs):
    case, _ = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        b_repo = ExecutionBlockRepository(worker_b)
        with worker_a.begin():
            _configure_transaction(worker_a)
            started = _start(worker_a, case)
            block = _test_block(worker_a)
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    b_repo.set_execution_block(case.ticket_id, block)
            _assert_lock_not_available(blocked.value)
        with worker_b.begin():
            _configure_transaction(worker_b)
            b_repo.set_execution_block(case.ticket_id, block)
            _assert_saved(worker_b, case, step_run_id=started.step_run_id)
        with worker_b.begin():
            _configure_transaction(worker_b)
            assert b_repo.get_execution_block(case.ticket_id) == block
            _assert_saved(worker_b, case, step_run_id=started.step_run_id)


def test_execution_block_locked_read_serialises_clear_postgresql(postgres_engine, committed_jobs):
    case, _ = committed_jobs
    with Session(postgres_engine) as worker_a, Session(postgres_engine) as worker_b:
        a_repo, b_repo = ExecutionBlockRepository(worker_a), ExecutionBlockRepository(worker_b)
        with worker_a.begin():
            _configure_transaction(worker_a)
            block = a_repo.set_execution_block(case.ticket_id, _test_block(worker_a))
        with worker_a.begin():
            _configure_transaction(worker_a)
            assert a_repo.get_execution_block(case.ticket_id, for_update=True) == block
            with pytest.raises(DBAPIError) as blocked:
                with worker_b.begin():
                    _configure_transaction(worker_b)
                    b_repo.clear_execution_block(case.ticket_id, block)
            _assert_lock_not_available(blocked.value)
        with worker_b.begin():
            _configure_transaction(worker_b)
            b_repo.clear_execution_block(case.ticket_id, block)
        with worker_b.begin():
            _configure_transaction(worker_b)
            assert b_repo.get_execution_block(case.ticket_id) is None
            _assert_saved(worker_b, case)
