"""PostgreSQL integration tests for StepRunRepository lease validation.

Uses the existing rollback-isolated db_session and seeded_job fixtures.
No committed test data, additional database roles, or schema changes.
Token rotation and attempt termination are simulated database changes;
claiming, renewing, and recovering a JobAttempt are not tested here.
"""

from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.step_run import StepRunRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult
from flows.job_flow import JobFlow

# Reuse the seed fixture from the four passing integration tests.
# Support both package and non-package pytest test directories.
if __package__:
    from .test_step_run_integration import seeded_job
else:
    from test_step_run_integration import seeded_job


def _start(session, case, flow, token):
    def select_ready_step(workflow, job):
        decision = flow.determine_eligible_step(workflow, job)
        if decision.status == "ready" and decision.step is not None:
            return decision.step.key
        return None

    return StepRunRepository(session).start_step_run(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=token,
        expected_state_version=1,
        step=case.workflow.steps[0],
        select_ready_step=select_ready_step,
    )


def _finalise(session, case, flow, token, started, result):
    return StepRunRepository(session).finalise_step_run(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=token,
        expected_state_version=started.state_version,
        step_run_id=started.step_run_id,
        result=result,
        resolve_transition=flow.resolve_transition,
    )


def _successful_result():
    return StepResult(
        status="completed",
        outcome="valid",
        outputs={"validation_result": {"valid": True, "bathrooms": 2}},
    )


def _snapshot(session, case):
    """Read actual database rows, not ORM identity-map attributes.

    Include all columns, so a change to status, timestamps, error_json,
    lease metadata, State.data, or output references is observable.
    The State and JobAttempt rows must exist. Runs/outputs are scoped to
    the seeded Job, not to unrelated application records.
    """
    state_table = State.__table__
    attempt_table = JobAttempt.__table__
    run_table = StepRun.__table__
    output_table = JobOutput.__table__

    states = session.execute(
        select(state_table).where(state_table.c.ticket_id == case.ticket_id)
        .order_by(state_table.c.version)
    ).mappings().all()

    attempts = session.execute(
        select(attempt_table)
        .where(attempt_table.c.job_id == case.job_id)
        .order_by(attempt_table.c.id)
    ).mappings().all()
    assert len(attempts) == 1
    assert attempts[0]["id"] == case.attempt_id

    runs = session.execute(
        select(run_table)
        .where(run_table.c.job_attempt_id.in_(
            select(attempt_table.c.id).where(attempt_table.c.job_id == case.job_id)
        ))
        .order_by(run_table.c.id)
    ).mappings().all()

    outputs = session.execute(
        select(output_table)
        .where(output_table.c.job_id == case.job_id)
        .order_by(output_table.c.id)
    ).mappings().all()

    return deepcopy({
        "states": [dict(row) for row in states],
        "attempts": [dict(row) for row in attempts],
        "runs": [dict(row) for row in runs],
        "outputs": [dict(row) for row in outputs],
    })


def _prepare_invalid_lease(session, case, scenario):
    """Prepare a rejected lease condition in a separate savepoint.

    Return the token the simulated Worker will present. Keep the
    State.version and workflow unchanged, so the intended lease guard
    is responsible for rejection.
    """
    token = case.lease_token

    with session.begin():
        attempt = session.get(JobAttempt, case.attempt_id)
        assert attempt is not None
        assert attempt.status == "running"
        assert attempt.lease_token == case.lease_token
        assert attempt.ended_at is None

        now = session.scalar(select(func.clock_timestamp()))
        assert attempt.lease_expires_at > now

        if scenario == "wrong_token":
            token = uuid4()
            assert token != attempt.lease_token
        elif scenario == "expired_lease":
            # Expire using PostgreSQL's actual wall clock. No sleep,
            # machine-clock dependency, or mocked database time.
            # At the subsequent repository check this value is expired.
            attempt.lease_expires_at = now
        elif scenario == "replaced_token":
            # Simulate a persisted change of token, not a real claim.
            attempt.lease_token = uuid4()
            assert attempt.lease_token != token
        elif scenario == "attempt_not_running":
            attempt.status = "yielded"
            attempt.ended_at = now
        else:
            raise AssertionError(f"Unknown scenario: {scenario}")

        session.flush()

    session.expunge_all()
    return token


SCENARIOS = [
    ("wrong_token", "Invalid lease token"),
    ("expired_lease", "Execution lease has expired"),
    ("replaced_token", "Invalid lease token"),
    ("attempt_not_running", "JobAttempt is not running"),
]


@pytest.mark.parametrize("phase", ["start", "finalise"])
@pytest.mark.parametrize("scenario, message", SCENARIOS,
                         ids=[case[0] for case in SCENARIOS])
def test_step_run_rejects_invalid_lease_postgresql(
    db_session, seeded_job, phase, scenario, message,
):
    case = seeded_job
    flow = JobFlow()
    started = None
    result = _successful_result()

    if phase == "finalise":
        # First start normally. In the expired_lease case this proves
        # that expiry takes place AFTER a successful start.
        with db_session.begin():
            started = _start(db_session, case, flow, case.lease_token)
        assert started.state_version == 2

    # Make the lease invalid BEFORE taking the baseline snapshot.
    # The invalidation itself must survive rejection of the operation.
    token = _prepare_invalid_lease(db_session, case, scenario)

    with db_session.begin():
        before = _snapshot(db_session, case)
        assert before["states"][-1]["version"] == (1 if phase == "start" else 2)
        assert before["outputs"] == []
        saved = StateData.model_validate(before["states"][-1]["data"])
        assert saved.outputs == {}
        if phase == "start":
            assert saved == case.initial_state
            assert before["runs"] == []
        else:
            assert saved == started.state_data
            assert len(before["runs"]) == 1
            assert before["runs"][0]["id"] == started.step_run_id
            assert before["runs"][0]["status"] == "running"
            assert before["runs"][0]["outcome"] is None
            assert before["runs"][0]["ended_at"] is None

    db_session.expunge_all()

    # Require the expected repository error, not a permission error,
    # unrelated validation error, or generic exception.
    with pytest.raises(ValueError, match=message):
        with db_session.begin():
            try:
                if phase == "start":
                    _start(db_session, case, flow, token)
                else:
                    _finalise(db_session, case, flow, token, started, result)
            except ValueError as error:
                # Verify rejection occurs without database changes even
                # BEFORE rollback. Flush pending ORM writes, if any.
                # Then re-raise to roll back the attempted transaction.
                if message in str(error):
                    db_session.flush()
                    assert _snapshot(db_session, case) == before
                raise

    assert not db_session.in_transaction()
    db_session.expunge_all()

    # Read all relevant rows again AFTER the failed transaction rolls
    # back, but BEFORE the fixture's final outer rollback.
    with db_session.begin():
        after = _snapshot(db_session, case)
        assert after == before


def test_current_lease_allows_start_and_finalise_postgresql(db_session, seeded_job):
    """A valid current token works even if the originally issued token changed."""
    case = seeded_job
    flow = JobFlow()
    current_token = uuid4()
    assert current_token != case.lease_token

    with db_session.begin():
        attempt = db_session.get(JobAttempt, case.attempt_id)
        assert attempt is not None
        assert attempt.status == "running"
        assert attempt.lease_token == case.lease_token
        assert attempt.lease_expires_at > db_session.scalar(
            select(func.clock_timestamp())
        )
        # Simulated token replacement only; this is not a Worker claim.
        attempt.lease_token = current_token
        db_session.flush()

    db_session.expunge_all()

    with db_session.begin():
        started = _start(db_session, case, flow, current_token)

    assert started.state_version == 2
    result = _successful_result()

    with db_session.begin():
        finalised = _finalise(
            db_session, case, flow, current_token, started, result,
        )

    db_session.expunge_all()
    with db_session.begin():
        saved = _snapshot(db_session, case)
        assert saved["states"][-1]["version"] == finalised.state_version == 3
        assert len(saved["runs"]) == 1
        run = saved["runs"][0]
        assert run["id"] == started.step_run_id
        assert run["status"] == "completed"
        assert run["outcome"] == "valid"
        assert run["ended_at"] is not None
        assert len(saved["outputs"]) == 1
        output = saved["outputs"][0]
        assert output["produced_by_step_run_id"] == started.step_run_id
        assert output["key"] == "validation_result"
        assert output["value_json"] == result.outputs["validation_result"]

        progress = StateData.model_validate(saved["states"][-1]["data"])
        assert progress == finalised.state_data
        assert progress.outputs == {"validation_result": output["id"]}
        assert progress.jobs[0].steps[0].status == "completed"
        assert progress.jobs[0].steps[1].status == "idle"
        assert saved["attempts"][0]["lease_token"] == current_token
        assert saved["attempts"][0]["status"] == "running"
        assert saved["attempts"][0]["ended_at"] is None

    # The existing db_session fixture rolls back everything at teardown.
