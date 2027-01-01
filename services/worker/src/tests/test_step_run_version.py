"""Real PostgreSQL integration tests for StepRunRepository State.version guards.

Uses the existing rollback-isolated db_session and seeded_job fixtures.
All versions are produced by actual start/finalise operations, not by
manually editing State.version. No committed test data or role changes.

Six parameterised cases plus one reload-and-retry case. The existing
concurrency suite separately tests independent connections and row locks.
"""

from copy import deepcopy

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

# Reuse the fixture from the four passing integration tests.
if __package__:
    from .test_step_run_integration import seeded_job
else:
    from test_step_run_integration import seeded_job


def _start(session, case, flow, version, step):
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
        step=step,
        select_ready_step=select_ready_step,
    )


def _successful_result():
    return StepResult(
        status="completed",
        outcome="valid",
        outputs={"validation_result": {"valid": True, "bathrooms": 2}},
    )


def _finalise(session, case, flow, started, version):
    return StepRunRepository(session).finalise_step_run(
        ticket_id=case.ticket_id,
        job_id=case.job_id,
        job_attempt_id=case.attempt_id,
        lease_token=case.lease_token,
        expected_state_version=version,
        step_run_id=started.step_run_id,
        result=_successful_result(),
        resolve_transition=flow.resolve_transition,
    )


def _snapshot(session, case):
    """Read all relevant columns directly from PostgreSQL, scoped to this Job."""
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


def _read_snapshot(session, case):
    session.expunge_all()
    with session.begin():
        return _snapshot(session, case)


def _prepare(session, case, flow, phase):
    """Establish a genuine v2 (finalise) or v3 (start) baseline."""
    with session.begin():
        started = _start(session, case, flow, 1, case.workflow.steps[0])
    assert started.state_version == 2

    if phase == "start":
        # Complete the first Step normally; the second is now eligible.
        with session.begin():
            finalised = _finalise(session, case, flow, started, 2)
        assert finalised.state_version == 3

    before = _read_snapshot(session, case)
    progress = StateData.model_validate(before["states"][-1]["data"])
    attempt = before["attempts"][0]
    assert attempt["lease_token"] == case.lease_token
    assert attempt["status"] == "running"
    assert attempt["ended_at"] is None
    with session.begin():
        assert attempt["lease_expires_at"] > session.scalar(
            select(func.clock_timestamp())
        )
    assert len(before["runs"]) == 1
    assert before["runs"][0]["id"] == started.step_run_id
    assert progress.jobs[0].status == "running"
    assert progress.ticket == case.initial_state.ticket
    assert progress.jobs[0].steps[1].status == "idle"

    if phase == "start":
        assert before["states"][-1]["version"] == 3
        assert progress == finalised.state_data
        assert before["runs"][0]["status"] == "completed"
        assert len(before["outputs"]) == 1
        assert progress.outputs == {"validation_result": before["outputs"][0]["id"]}
        decision = flow.determine_eligible_step(case.workflow, progress.jobs[0])
        assert decision.status == "ready"
        assert decision.step is not None
        assert decision.step.key == "generate_quote"
    else:
        assert phase == "finalise"
        assert before["states"][-1]["version"] == 2
        assert progress == started.state_data
        assert before["runs"][0]["status"] == "running"
        assert before["runs"][0]["outcome"] is None
        assert before["runs"][0]["ended_at"] is None
        assert progress.jobs[0].steps[0].status == "running"
        assert before["outputs"] == []
        assert progress.outputs == {}

    return started, before


def _operate(session, case, flow, phase, started, version):
    if phase == "start":
        return _start(session, case, flow, version, case.workflow.steps[1])
    return _finalise(session, case, flow, started, version)


def _assert_version_rejected(session, case, operation, before):
    session.expunge_all()
    # A wrong exception (including a lease or permissions error) fails.
    # Verify the operation made no changes BEFORE rollback as well.
    with pytest.raises(ValueError, match="State version mismatch"):
        with session.begin():
            try:
                operation()
            except ValueError as error:
                if "State version mismatch" in str(error):
                    session.flush()
                    assert _snapshot(session, case) == before
                raise
    assert not session.in_transaction()
    assert _read_snapshot(session, case) == before


def _assert_success(session, case, phase, result, before):
    after = _read_snapshot(session, case)
    assert after["states"][:-1] == before["states"]
    old = StateData.model_validate(before["states"][-1]["data"])
    saved = StateData.model_validate(after["states"][-1]["data"])
    assert after["states"][-1]["version"] == result.state_version
    assert result.state_version == before["states"][-1]["version"] + 1
    assert saved == result.state_data
    assert saved.ticket == old.ticket
    assert saved.jobs[0].id == case.job_id
    assert saved.jobs[0].workflow_id == old.jobs[0].workflow_id
    assert saved.jobs[0].status == "running"
    assert after["attempts"] == before["attempts"]

    if phase == "start":
        # The existing completed StepRun and output must remain intact.
        assert len(after["runs"]) == 2
        runs = {row["id"]: row for row in after["runs"]}
        old_run = before["runs"][0]
        assert runs[old_run["id"]] == old_run
        run = runs[result.step_run_id]
        assert run["job_attempt_id"] == case.attempt_id
        assert run["step_key"] == "generate_quote"
        assert run["status"] == "running"
        assert run["outcome"] is None
        assert run["ended_at"] is None
        assert run["operation_key"] == f"{case.job_id}:generate_quote"
        assert saved.jobs[0].steps[0] == old.jobs[0].steps[0]
        assert saved.jobs[0].steps[1].status == "running"
        assert saved.jobs[0].steps[1].step_run_id == result.step_run_id
        assert after["outputs"] == before["outputs"]
        assert saved.outputs == old.outputs
    else:
        assert len(after["runs"]) == 1
        run = after["runs"][0]
        assert run["id"] == before["runs"][0]["id"]
        assert run["status"] == "completed"
        assert run["outcome"] == "valid"
        assert run["ended_at"] is not None
        assert len(after["outputs"]) == 1
        output = after["outputs"][0]
        assert output["job_id"] == case.job_id
        assert output["produced_by_step_run_id"] == run["id"]
        assert output["key"] == "validation_result"
        assert output["type"] == "value"
        assert output["value_json"] == _successful_result().outputs["validation_result"]
        assert saved.outputs == {"validation_result": output["id"]}
        assert saved.jobs[0].steps[0].status == "completed"
        assert saved.jobs[0].steps[0].outcome == "valid"
        assert saved.jobs[0].steps[0].step_run_id == run["id"]
        assert saved.jobs[0].steps[1] == old.jobs[0].steps[1]


@pytest.mark.parametrize("phase", ["start", "finalise"])
@pytest.mark.parametrize(
    "version_offset", [0, -1, 1], ids=["current", "stale", "future"]
)
def test_step_run_state_version_postgresql(
    db_session, seeded_job, phase, version_offset,
):
    case = seeded_job
    flow = JobFlow()
    started, before = _prepare(db_session, case, flow, phase)
    expected_version = before["states"][-1]["version"] + version_offset

    def operation():
        return _operate(db_session, case, flow, phase, started, expected_version)

    if version_offset == 0:
        with db_session.begin():
            result = operation()
        _assert_success(db_session, case, phase, result, before)
    else:
        _assert_version_rejected(db_session, case, operation, before)


def test_reload_state_and_retry_postgresql(db_session, seeded_job):
    """A stale caller reloads State and retries an otherwise eligible Step."""
    case = seeded_job
    flow = JobFlow()
    first_started, before = _prepare(db_session, case, flow, "start")

    # Version 2 is a genuine previously observed version. The earlier
    # finalisation has advanced State to version 3.
    stale_version = first_started.state_version
    assert stale_version == 2
    assert before["states"][-1]["version"] == 3
    _assert_version_rejected(
        db_session,
        case,
        lambda: _start(db_session, case, flow, stale_version, case.workflow.steps[1]),
        before,
    )

    # Reload the actual row, replay the routing decision, and use the
    # newly observed version. A new lease or changed status would still
    # be subject to all of the repository's existing eligibility checks.
    with db_session.begin():
        version, data = db_session.execute(
            select(State.version, State.data).where(State.ticket_id == case.ticket_id)
            .order_by(State.version.desc()).limit(1)
        ).one()
        assert version == 3
        progress = StateData.model_validate(data)
        decision = flow.determine_eligible_step(case.workflow, progress.jobs[0])
        assert decision.status == "ready"
        assert decision.step is not None
        assert decision.step.key == "generate_quote"
        retried = _start(db_session, case, flow, version, decision.step)

    assert retried.state_version == 4
    _assert_success(db_session, case, "start", retried, before)

    # db_session rolls back every test-created record at fixture teardown.
