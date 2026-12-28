"""PostgreSQL checks for immutable per-Ticket State history."""

from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, ProgrammingError

from backend_core.db.models.state import State
from backend_core.db.models.ticket import Ticket
from backend_core.repositories.state import StateRepository
from backend_core.schemas.state import StateData

if __package__:
    from .test_execution_constraints import constraint_step_run_id
    from .test_step_run_integration import seeded_job
else:
    from test_execution_constraints import constraint_step_run_id
    from test_step_run_integration import seeded_job


@pytest.mark.parametrize("seeded_job", ["without_state"], indirect=True)
def test_state_defaults_to_version_one(db_session, seeded_job):
    with db_session.begin():
        snapshot = State(
            ticket_id=seeded_job.ticket_id,
            data=seeded_job.initial_state.model_dump(mode="json"),
        )
        db_session.add(snapshot)
        db_session.flush()
        assert snapshot.version == 1
        assert snapshot.created_at is not None


def test_state_rejects_another_tickets_progress(db_session, seeded_job):
    ticket_id = seeded_job.ticket_id
    states = StateRepository(db_session)
    data = seeded_job.initial_state.model_dump(mode="json")
    other_ticket_id = uuid4()
    data["ticket"]["id"] = str(other_ticket_id)
    with db_session.begin():
        db_session.scalar(select(Ticket.id).where(Ticket.id == ticket_id).with_for_update())
        current = states.require_current(ticket_id, 1)
        with pytest.raises(ValueError, match="State Ticket mismatch"):
            states.stage_next(current, StateData.model_validate(data))
        db_session.flush()
        assert states.latest(ticket_id).id == current.id
        assert states.latest(other_ticket_id) is None


def test_state_appends_without_changing_prior_snapshot(db_session, seeded_job, constraint_step_run_id):
    ticket_id = seeded_job.ticket_id
    original = seeded_job.initial_state.model_dump(mode="json")
    started = seeded_job.initial_state.model_dump(mode="json")
    started["jobs"][0]["steps"][0].update(status="running", step_run_id=str(constraint_step_run_id))
    with db_session.begin():
        db_session.add(State(ticket_id=ticket_id, version=2, data=started))

    with db_session.begin():
        snapshots = db_session.scalars(
            select(State).where(State.ticket_id == ticket_id).order_by(State.version.desc())
        ).all()
        assert [(s.version, s.data) for s in snapshots] == [(2, started), (1, original)]
        assert snapshots[0].id != snapshots[1].id


@pytest.mark.parametrize(
    "seeded_job,version,sqlstate",
    [
        ("without_state", 2, "23514"),
        (False, 0, "23514"),
        (False, 1, "23505"),
        (False, 3, "23514"),
    ],
    indirect=["seeded_job"],
    ids=["missing_first_version", "nonpositive", "duplicate", "gap"],
)
def test_state_rejects_invalid_version(db_session, seeded_job, version, sqlstate):
    with pytest.raises(IntegrityError) as error:
        with db_session.begin():
            db_session.add(State(
                ticket_id=seeded_job.ticket_id,
                data=seeded_job.initial_state.model_dump(mode="json"),
                version=version,
            ))
    assert error.value.orig.sqlstate == sqlstate
    if sqlstate == "23505":
        assert error.value.orig.diag.constraint_name == "uq_states_ticket_version"


@pytest.mark.parametrize(
    "statement", [update(State).values(data={}), delete(State)], ids=["update", "delete"],
)
def test_state_app_role_cannot_change_history(db_session, seeded_job, statement):
    with pytest.raises(ProgrammingError) as error:
        with db_session.begin():
            db_session.execute(statement.where(State.ticket_id == seeded_job.ticket_id))
    assert error.value.orig.sqlstate == "42501"
