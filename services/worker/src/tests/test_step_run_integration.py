"""Real PostgreSQL integration tests for starting and finalising a StepRun.

Uses the rollback-isolated db_session fixture in tests/conftest.py.
No application data is reused; all records are created by this test.
"""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult, WorkflowDefinition
from flows.job_flow import JobFlow


@pytest.fixture
def seeded_job(db_session, request):
    suffix = uuid4().hex
    ticket_type_key = f"pytest_booking_{suffix}"
    workflow_id = uuid4()
    ticket_type_id = uuid4()
    ticket_id = uuid4()
    job_id = uuid4()
    attempt_id = uuid4()
    lease_token = uuid4()
    # Only the new cross-Job guard tests request a second planned Job.
    successor_job_id = uuid4() if getattr(request, "param", False) else None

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

    job_plan = [{"name": "Prepare quote", "workflow_id": str(workflow_id)}]
    job_progress = [{
        "id": str(job_id),
        "workflow_id": str(workflow_id),
        "job_context_id": None,
        "status": "running",
        "steps": [
            {"key": step.key, "status": "idle"}
            for step in workflow.steps
        ],
    }]
    if successor_job_id is not None:
        job_plan.append({"name": "Next planned Job", "workflow_id": str(workflow_id)})
        job_progress.append({
            "id": str(successor_job_id),
            "workflow_id": str(workflow_id),
            "job_context_id": None,
            "status": "idle",
            "steps": [
                {"key": step.key, "status": "idle"}
                for step in workflow.steps
            ],
        })

    initial_state = StateData.model_validate({
        "ticket": {
            "id": str(ticket_id),
            "type": ticket_type_key,
            "status": "in_progress",
        },
        "jobs": job_progress,
        "outputs": {},
    })

    # Each flush ensures referenced rows exist before dependent rows
    # are inserted, even if the ORM models declare no relationships.
    with db_session.begin():
        db_session.add(Workflow(
            id=workflow_id,
            key=f"pytest_quote_{suffix}",
            name="Integration test workflow",
            version=1,
            definition=workflow.model_dump(mode="json", exclude_none=True),
            is_active=False,
        ))
        db_session.flush()

        db_session.add(TicketType(
            id=ticket_type_id,
            key=ticket_type_key,
            name="Integration test ticket type",
            version=1,
            job_plan={"jobs": job_plan},
            is_active=False,
        ))
        db_session.flush()

        db_session.add(Ticket(
            id=ticket_id,
            ticket_type_id=ticket_type_id,
            customer_property_id=None,
            request_key=f"pytest:{suffix}",
            request_json={"bathrooms": 2},
        ))
        db_session.flush()

        db_session.add(Job(
            id=job_id,
            ticket_id=ticket_id,
            workflow_id=workflow_id,
            name="Prepare quote",
            creation_key="plan:0",
        ))
        db_session.flush()

        if successor_job_id is not None:
            db_session.add(Job(
                id=successor_job_id,
                ticket_id=ticket_id,
                workflow_id=workflow_id,
                name="Next planned Job",
                creation_key="plan:1",
            ))
            db_session.flush()

        db_session.add(State(
            id=uuid4(),
            ticket_id=ticket_id,
            data=initial_state.model_dump(mode="json"),
            version=1,
        ))

        # Seed an already claimed JobAttempt. This test is not testing
        # the claim operation, which belongs to JobFlowManager.
        now = db_session.scalar(select(func.clock_timestamp()))
        attempt_data = {
            "id": attempt_id,
            "job_id": job_id,
            "attempt_no": 1,
            "status": "running",
            "started_at": now,
            "ended_at": None,
            "lease_token": lease_token,
            "lease_expires_at": now + timedelta(minutes=5),
            "error_json": None,
        }

        # Support the worker_id column if present in the current model;
        # previous model drafts differed on execution metadata.
        worker_column = JobAttempt.__table__.columns.get("worker_id")
        if worker_column is not None:
            attempt_data["worker_id"] = (
                uuid4()
                if worker_column.type.python_type is UUID
                else f"pytest-{suffix}"
            )

        db_session.add(JobAttempt(**attempt_data))
        db_session.flush()

    # The Session released its savepoint, but the outer transaction
    # remains uncommitted and will be rolled back by db_session.
    return SimpleNamespace(
        ticket_id=ticket_id,
        job_id=job_id,
        attempt_id=attempt_id,
        lease_token=lease_token,
        workflow=workflow,
        initial_state=initial_state,
        successor_job_id=successor_job_id,
    )


def test_start_step_run_postgresql(db_session, seeded_job):
    case = seeded_job
    flow = JobFlow()

    def select_ready_step(workflow, job):
        decision = flow.determine_eligible_step(workflow, job)

        if decision.status == "ready" and decision.step is not None:
            return decision.step.key

        return None

    # Start a real StepRun using the actual repository and Session.
    with db_session.begin():
        repository = StepRunRepository(db_session)

        started = repository.start_step_run(
            ticket_id=case.ticket_id,
            job_id=case.job_id,
            job_attempt_id=case.attempt_id,
            lease_token=case.lease_token,
            expected_state_version=1,
            step=case.workflow.steps[0],
            select_ready_step=select_ready_step,
        )

    # Discard ORM identity-map entries so verification reads the DB.
    db_session.expunge_all()

    with db_session.begin():
        run = db_session.get(StepRun, started.step_run_id)
        state = db_session.scalar(
            select(State).where(State.ticket_id == case.ticket_id)
        )

        assert run is not None
        assert state is not None

        assert run.job_attempt_id == case.attempt_id
        assert run.step_key == "validate_request"
        assert run.status == "running"
        assert run.outcome is None
        assert run.started_at is not None
        assert run.ended_at is None
        assert run.error_json is None
        assert run.operation_key == f"{case.job_id}:validate_request"
        assert started.operation_key == run.operation_key

        assert state.version == 2
        assert started.state_version == 2

        saved = StateData.model_validate(state.data)
        assert saved == started.state_data
        assert saved.ticket == case.initial_state.ticket
        assert saved.ticket.status == "in_progress"
        assert saved.ticket.closure_reason is None
        assert saved.outputs == case.initial_state.outputs

        job = saved.jobs[0]
        assert job.id == case.job_id
        assert job.status == "running"
        assert job.outcome is None
        assert job.steps[0].status == "running"
        assert job.steps[0].step_run_id == run.id
        assert job.steps[0].outcome is None
        assert job.steps[1] == case.initial_state.jobs[0].steps[1]

        run_count = db_session.scalar(
            select(func.count())
            .select_from(StepRun)
            .where(StepRun.job_attempt_id == case.attempt_id)
        )
        assert run_count == 1


# Test 2: Complete StepRun finalisation in PostgreSQL.

def test_finalise_step_run_postgresql(db_session, seeded_job):
    case = seeded_job
    flow = JobFlow()

    def select_ready_step(workflow, job):
        decision = flow.determine_eligible_step(workflow, job)

        if decision.status == "ready" and decision.step is not None:
            return decision.step.key

        return None

    # Transaction 1: start execution.
    with db_session.begin():
        repository = StepRunRepository(db_session)

        started = repository.start_step_run(
            ticket_id=case.ticket_id,
            job_id=case.job_id,
            job_attempt_id=case.attempt_id,
            lease_token=case.lease_token,
            expected_state_version=1,
            step=case.workflow.steps[0],
            select_ready_step=select_ready_step,
        )

    assert started.state_version == 2
    assert started.state_data.outputs == {}

    # Simulate a successful handler result outside the Session transaction.
    # The output is a JSON value, so no additional business row is required.
    validation_result = {
        "valid": True,
        "bathrooms": 2,
    }

    result = StepResult(
        status="completed",
        outcome="valid",
        outputs={"validation_result": validation_result},
    )

    # Transaction 2: finalise the real StepRun, save the JobOutput,
    # and update State in the same Session transaction/savepoint.
    with db_session.begin():
        repository = StepRunRepository(db_session)

        finalised = repository.finalise_step_run(
            ticket_id=case.ticket_id,
            job_id=case.job_id,
            job_attempt_id=case.attempt_id,
            lease_token=case.lease_token,
            expected_state_version=started.state_version,
            step_run_id=started.step_run_id,
            result=result,
            resolve_transition=flow.resolve_transition,
        )

    # Verify persisted rows, not just the in-memory return value.
    db_session.expunge_all()

    with db_session.begin():
        run = db_session.get(StepRun, started.step_run_id)
        state = db_session.scalar(
            select(State).where(State.ticket_id == case.ticket_id)
        )
        outputs = db_session.scalars(
            select(JobOutput).where(JobOutput.job_id == case.job_id)
        ).all()
        attempt = db_session.get(JobAttempt, case.attempt_id)

        # StepRun: the original running record is finalised.
        assert run is not None
        assert run.id == started.step_run_id
        assert run.job_attempt_id == case.attempt_id
        assert run.step_key == "validate_request"
        assert run.status == "completed"
        assert run.outcome == "valid"
        assert run.started_at is not None
        assert run.ended_at is not None
        assert run.ended_at >= run.started_at
        assert run.operation_key == started.operation_key
        assert run.error_json is None

        assert db_session.scalar(
            select(func.count())
            .select_from(StepRun)
            .where(StepRun.job_attempt_id == case.attempt_id)
        ) == 1

        # JobOutput: exactly one new output with correct provenance.
        assert len(outputs) == 1
        output = outputs[0]
        assert output.id is not None
        assert output.job_id == case.job_id
        assert output.produced_by_step_run_id == run.id
        assert output.key == "validation_result"
        assert output.type == "value"
        assert output.value_json == validation_result

        # State: verify the new version and exact output selection.
        assert state is not None
        assert state.version == 3
        assert finalised.state_version == 3

        saved = StateData.model_validate(state.data)
        assert saved == finalised.state_data
        assert saved.ticket == case.initial_state.ticket
        assert saved.ticket.status == "in_progress"
        assert saved.ticket.closure_reason is None
        assert saved.outputs == {"validation_result": output.id}

        job = saved.jobs[0]
        assert job.id == case.job_id
        assert job.workflow_id == case.initial_state.jobs[0].workflow_id
        assert job.status == "running"
        assert job.outcome is None
        assert job.steps[0].status == "completed"
        assert job.steps[0].outcome == "valid"
        assert job.steps[0].step_run_id == run.id
        assert job.steps[1] == case.initial_state.jobs[0].steps[1]

        # JobFlow may now select the next Step from the saved progress.
        decision = flow.determine_eligible_step(case.workflow, job)
        assert decision.status == "ready"
        assert decision.step is not None
        assert decision.step.key == "generate_quote"

        # JobAttempt remains running; its lifecycle is managed separately.
        assert attempt is not None
        assert attempt.status == "running"
        assert attempt.ended_at is None
        assert attempt.lease_token == case.lease_token

    # db_session rolls back all test records at fixture teardown.

@pytest.mark.parametrize(
    "failure_point",
    ["after_job_outputs", "after_state_update"],
)
def test_finalise_step_run_rollback_postgresql(
    db_session,
    seeded_job,
    monkeypatch,
    failure_point,
):
    case = seeded_job
    flow = JobFlow()

    def select_ready_step(workflow, job):
        decision = flow.determine_eligible_step(workflow, job)
        if decision.status == "ready" and decision.step is not None:
            return decision.step.key
        return None

    # 1. Establish a running StepRun in its own transaction/savepoint.
    with db_session.begin():
        repository = StepRunRepository(db_session)
        started = repository.start_step_run(
            ticket_id=case.ticket_id,
            job_id=case.job_id,
            job_attempt_id=case.attempt_id,
            lease_token=case.lease_token,
            expected_state_version=1,
            step=case.workflow.steps[0],
            select_ready_step=select_ready_step,
        )

    assert started.state_version == 2
    assert started.state_data.outputs == {}

    # Read actual SQL rows rather than relying on the ORM identity map.
    run_query = select(
        StepRun.status,
        StepRun.outcome,
        StepRun.ended_at,
        StepRun.started_at,
        StepRun.operation_key,
        StepRun.error_json,
    ).where(StepRun.id == started.step_run_id)

    state_query = select(
        State.version,
        State.data,
    ).where(State.ticket_id == case.ticket_id)

    output_query = select(JobOutput.id).where(
        JobOutput.job_id == case.job_id
    )

    db_session.expunge_all()
    with db_session.begin():
        original_run = db_session.execute(run_query).one()
        original_state = db_session.execute(state_query).one()

        assert original_run.status == "running"
        assert original_run.outcome is None
        assert original_run.ended_at is None
        assert original_state.version == 2
        assert StateData.model_validate(original_state.data) == started.state_data
        assert db_session.scalars(output_query).all() == []

    result = StepResult(
        status="completed",
        outcome="valid",
        outputs={
            "validation_result": {"valid": True, "bathrooms": 2},
        },
    )

    finalise_arguments = dict(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=case.lease_token,
        expected_state_version=started.state_version,
        step_run_id=started.step_run_id,
        result=result,
        resolve_transition=flow.resolve_transition,
    )

    class InjectedFinalisationError(RuntimeError):
        """Intentional failure after real database writes."""

    original_stage_state_update = StepRunRepository._stage_state_update
    injected_output_ids = []

    def fail_during_state_update(repository, staged, output_ids):
        assert repository._session is db_session
        assert set(output_ids) == {"validation_result"}
        injected_output_ids.append(output_ids["validation_result"])

        if failure_point == "after_state_update":
            original_stage_state_update(repository, staged, output_ids)

        # Send pending SQL writes to PostgreSQL without committing.
        db_session.flush()

        changed_run = db_session.execute(run_query).one()
        changed_state = db_session.execute(state_query).one()

        assert changed_run.status == "completed"
        assert changed_run.outcome == "valid"
        assert changed_run.ended_at is not None
        assert db_session.scalars(output_query).all() == injected_output_ids

        if failure_point == "after_job_outputs":
            assert changed_state == original_state
        else:
            assert changed_state.version == 3
            saved = StateData.model_validate(changed_state.data)
            assert saved.jobs[0].steps[0].status == "completed"
            assert saved.outputs == output_ids

        raise InjectedFinalisationError(failure_point)

    # 2. Fail inside the finalisation transaction. The exception must
    # leave session.begin() so SQLAlchemy rolls back the savepoint.
    with monkeypatch.context() as patch:
        patch.setattr(
            StepRunRepository,
            "_stage_state_update",
            fail_during_state_update,
        )

        with pytest.raises(InjectedFinalisationError, match=failure_point):
            with db_session.begin():
                repository = StepRunRepository(db_session)
                repository.finalise_step_run(**finalise_arguments)

    assert len(injected_output_ids) == 1
    assert not db_session.in_transaction()
    db_session.expunge_all()

    # 3. Verify rollback BEFORE the fixture's outer transaction cleanup.
    with db_session.begin():
        restored_run = db_session.execute(run_query).one()
        restored_state = db_session.execute(state_query).one()

        assert restored_run == original_run
        assert restored_state == original_state
        assert db_session.scalars(output_query).all() == []
        assert db_session.get(JobOutput, injected_output_ids[0]) is None

        assert db_session.scalar(
            select(func.count())
            .select_from(StepRun)
            .where(StepRun.job_attempt_id == case.attempt_id)
        ) == 1

        saved = StateData.model_validate(restored_state.data)
        assert saved == started.state_data
        assert saved.jobs[0].status == "running"
        assert saved.jobs[0].steps[0].status == "running"
        assert saved.jobs[0].steps[0].step_run_id == started.step_run_id
        assert saved.jobs[0].steps[1].status == "idle"
        assert saved.outputs == {}

    # 4. Retry persistence using the same result and lease, without
    # executing the handler again.
    with db_session.begin():
        repository = StepRunRepository(db_session)
        finalised = repository.finalise_step_run(**finalise_arguments)

    db_session.expunge_all()
    with db_session.begin():
        run = db_session.execute(run_query).one()
        state = db_session.execute(state_query).one()
        outputs = db_session.scalars(
            select(JobOutput).where(JobOutput.job_id == case.job_id)
        ).all()

        assert run.status == "completed"
        assert run.outcome == "valid"
        assert run.ended_at is not None
        assert state.version == finalised.state_version == 3
        assert len(outputs) == 1
        assert outputs[0].produced_by_step_run_id == started.step_run_id
        assert outputs[0].key == "validation_result"
        assert outputs[0].value_json == result.outputs["validation_result"]

        saved = StateData.model_validate(state.data)
        assert saved == finalised.state_data
        assert saved.outputs == {"validation_result": outputs[0].id}
        assert saved.jobs[0].steps[0].status == "completed"
        assert saved.jobs[0].steps[1].status == "idle"

    # The outer db_session fixture rolls back all test-created records.



# Status architecture regression tests. These deliberately use the real
# repository, database rows, and caller-owned savepoints. They do not
# implement TicketFlow, claiming, or recovery.

def _ready_step(workflow, job):
    decision = JobFlow().determine_eligible_step(workflow, job)
    return decision.step.key if decision.status == "ready" and decision.step else None


def _start_arguments(case, version, step_index=0):
    return dict(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=case.lease_token,
        expected_state_version=version,
        step=case.workflow.steps[step_index],
        select_ready_step=_ready_step,
    )


def _finalise_arguments(case, version, run_id, result):
    return dict(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=case.lease_token,
        expected_state_version=version,
        step_run_id=run_id,
        result=result,
        resolve_transition=JobFlow().resolve_transition,
    )


def _validation_result(declined=False):
    return StepResult(
        status="completed",
        outcome="unsupported_service" if declined else "valid",
        outputs={"validation_result": {"valid": not declined}},
    )


def _read_execution_rows(session, ticket_id):
    """Read all affected rows, including timestamps and JSON, via SQL."""
    jobs = select(Job.id).where(Job.ticket_id == ticket_id)
    attempts = select(JobAttempt.id).where(JobAttempt.job_id.in_(jobs))
    tables = (
        (State.__table__, State.__table__.c.ticket_id == ticket_id),
        (JobAttempt.__table__, JobAttempt.__table__.c.job_id.in_(jobs)),
        (StepRun.__table__, StepRun.__table__.c.job_attempt_id.in_(attempts)),
        (JobOutput.__table__, JobOutput.__table__.c.job_id.in_(jobs)),
    )
    return deepcopy({
        table.name: [dict(row) for row in session.execute(
            select(table).where(predicate).order_by(table.c.id)
        ).mappings()]
        for table, predicate in tables
    })


def _assert_guard_rejects(session, ticket_id, operation, message):
    session.expunge_all()
    with session.begin():
        before = _read_execution_rows(session, ticket_id)

    with pytest.raises(ValueError, match=message):
        with session.begin():
            try:
                operation()
            except ValueError as error:
                if message in str(error):
                    # Verify rejection did not write even before rollback.
                    session.flush()
                    assert _read_execution_rows(session, ticket_id) == before
                raise

    session.expunge_all()
    with session.begin():
        assert _read_execution_rows(session, ticket_id) == before


def _complete_declined_job(session, case):
    with session.begin():
        started = StepRunRepository(session).start_step_run(
            **_start_arguments(case, 1)
        )
    with session.begin():
        finalised = StepRunRepository(session).finalise_step_run(
            **_finalise_arguments(
                case, started.state_version, started.step_run_id,
                _validation_result(declined=True),
            )
        )
    return started, finalised


def test_terminal_decline_postgresql(db_session, seeded_job):
    case = seeded_job
    started, finalised = _complete_declined_job(db_session, case)
    db_session.expunge_all()

    with db_session.begin():
        state = db_session.scalar(select(State).where(State.ticket_id == case.ticket_id))
        run = db_session.get(StepRun, started.step_run_id)
        output = db_session.scalar(select(JobOutput).where(JobOutput.job_id == case.job_id))
        attempt = db_session.get(JobAttempt, case.attempt_id)
        saved = StateData.model_validate(state.data)

        assert state.version == finalised.state_version == 3
        assert saved == finalised.state_data
        assert saved.ticket == case.initial_state.ticket
        assert saved.ticket.status == "in_progress"
        assert saved.ticket.closure_reason is None
        job = saved.jobs[0]
        assert job.status == "completed"
        assert job.outcome == "declined"
        assert job.steps[0].status == "completed"
        assert job.steps[0].outcome == "unsupported_service"
        assert job.steps[0].step_run_id == run.id
        assert job.steps[1] == case.initial_state.jobs[0].steps[1]
        assert run.status == "completed"
        assert run.outcome == "unsupported_service"
        assert run.ended_at is not None
        assert run.error_json is None
        assert output is not None
        assert output.produced_by_step_run_id == run.id
        assert output.value_json == {"valid": False}
        assert saved.outputs == {"validation_result": output.id}
        assert db_session.scalar(select(func.count()).select_from(JobOutput).where(
            JobOutput.job_id == case.job_id
        )) == 1
        assert attempt.status == "running"  # Attempt release is separate.
        decision = JobFlow().determine_eligible_step(case.workflow, job)
        assert decision.status == "completed"
        assert decision.step is None

    # A terminal business decline cannot execute the remaining Step.
    _assert_guard_rejects(db_session, case.ticket_id, lambda:
        StepRunRepository(db_session).start_step_run(**_start_arguments(case, 3, 1)),
        "Job is not running",
    )


@pytest.mark.parametrize("phase", ["start", "finalise"])
@pytest.mark.parametrize("ticket_status", ["open", "closed"])
def test_ticket_lifecycle_guard_postgresql(db_session, seeded_job, phase, ticket_status):
    case = seeded_job
    started = None
    if phase == "finalise":
        with db_session.begin():
            started = StepRunRepository(db_session).start_step_run(**_start_arguments(case, 1))

    # Deliberately simulate a stale/inconsistent lifecycle while keeping the
    # attempt lease, Job status, Step references and version guard valid.
    with db_session.begin():
        state = db_session.scalar(select(State).where(State.ticket_id == case.ticket_id))
        data = deepcopy(state.data)
        data["ticket"].update(
            status=ticket_status,
            closure_reason="cancelled" if ticket_status == "closed" else None,
        )
        state.data = StateData.model_validate(data).model_dump(mode="json")
        state.version += 1
        version = state.version
        db_session.flush()

    def operation():
        repository = StepRunRepository(db_session)
        if phase == "start":
            repository.start_step_run(**_start_arguments(case, version))
        else:
            repository.finalise_step_run(**_finalise_arguments(
                case, version, started.step_run_id, _validation_result(),
            ))

    _assert_guard_rejects(db_session, case.ticket_id, operation, "Ticket is not in_progress")


@pytest.mark.parametrize("seeded_job", [True], indirect=True, ids=["two_jobs"])
@pytest.mark.parametrize("phase", ["start", "finalise"])
def test_previous_declined_job_guard_postgresql(db_session, seeded_job, phase):
    case = seeded_job
    assert case.successor_job_id is not None
    _, finalised = _complete_declined_job(db_session, case)
    assert finalised.state_data.jobs[0].outcome == "declined"
    assert finalised.state_data.jobs[1].status == "idle"

    # Simulate an erroneous dispatch/claim of the next Job. For finalise,
    # also simulate a persisted running StepRun: this deliberately tests
    # defence in depth, not a legitimate path through the claim operation.
    successor = SimpleNamespace(
        ticket_id=case.ticket_id,
        job_id=case.successor_job_id,
        attempt_id=uuid4(),
        lease_token=uuid4(),
        workflow=case.workflow,
    )
    successor_run_id = None
    with db_session.begin():
        state = db_session.scalar(select(State).where(State.ticket_id == case.ticket_id))
        now = db_session.scalar(select(func.clock_timestamp()))
        previous_attempt = db_session.get(JobAttempt, case.attempt_id)
        previous_attempt.status = "completed"
        previous_attempt.ended_at = now
        db_session.flush()

        attempt_data = dict(
            id=successor.attempt_id,
            job_id=successor.job_id,
            attempt_no=1,
            status="running",
            started_at=now,
            ended_at=None,
            lease_token=successor.lease_token,
            lease_expires_at=now + timedelta(minutes=5),
            error_json=None,
        )
        worker_column = JobAttempt.__table__.columns.get("worker_id")
        if worker_column is not None:
            attempt_data["worker_id"] = (
                uuid4() if worker_column.type.python_type is UUID else f"pytest-{uuid4().hex}"
            )
        db_session.add(JobAttempt(**attempt_data))
        db_session.flush()

        data = deepcopy(state.data)
        data["jobs"][1]["status"] = "running"
        if phase == "finalise":
            successor_run_id = uuid4()
            db_session.add(StepRun(
                id=successor_run_id,
                job_attempt_id=successor.attempt_id,
                step_key=successor.workflow.steps[0].key,
                status="running",
                outcome=None,
                operation_key=f"{successor.job_id}:{successor.workflow.steps[0].key}",
                started_at=now,
                ended_at=None,
                error_json=None,
            ))
            data["jobs"][1]["steps"][0].update(
                status="running", step_run_id=str(successor_run_id),
            )
        state.data = StateData.model_validate(data).model_dump(mode="json")
        state.version += 1
        version = state.version
        db_session.flush()

    def operation():
        repository = StepRunRepository(db_session)
        if phase == "start":
            repository.start_step_run(**_start_arguments(successor, version))
        else:
            repository.finalise_step_run(**_finalise_arguments(
                successor, version, successor_run_id, _validation_result(),
            ))

    _assert_guard_rejects(
        db_session, case.ticket_id, operation, "Previous Job has declined outcome",
    )
