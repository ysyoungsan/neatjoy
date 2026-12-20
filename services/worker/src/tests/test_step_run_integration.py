"""Real PostgreSQL integration tests for starting and finalising a StepRun.

Uses the rollback-isolated db_session fixture in tests/conftest.py.
No application data is reused; all records are created by this test.
"""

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
def seeded_job(db_session):
    suffix = uuid4().hex
    ticket_type_key = f"pytest_booking_{suffix}"
    workflow_id = uuid4()
    ticket_type_id = uuid4()
    ticket_id = uuid4()
    job_id = uuid4()
    attempt_id = uuid4()
    lease_token = uuid4()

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
            "status": "open",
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
            job_plan={
                "jobs": [
                    {
                        "name": "Prepare quote",
                        "workflow_id": str(workflow_id),
                    },
                ],
            },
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
        assert saved.outputs == case.initial_state.outputs

        job = saved.jobs[0]
        assert job.id == case.job_id
        assert job.status == "running"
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
        assert saved.outputs == {"validation_result": output.id}

        job = saved.jobs[0]
        assert job.id == case.job_id
        assert job.workflow_id == case.initial_state.jobs[0].workflow_id
        assert job.status == "running"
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

