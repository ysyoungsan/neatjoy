"""Real PostgreSQL integration test for starting a StepRun.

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
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import WorkflowDefinition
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
