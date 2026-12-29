"""Context selection is part of the normal PostgreSQL claim transaction."""

from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import ProgrammingError

from backend_core.db.models import ContextItem, JobContext, JobContextItem, State
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.workflow import StepInput

from .test_job_attempt_integration import (
    _assert_rejected, _claim, _end, _finish_steps, _new_claim_case, _seed_unclaimed_job, _snapshot,
)
from .test_job_resumption import _discover, _next, _release, _resume


def _rule(key, version=1, active=True):
    return ContextItem(id=uuid4(), key=key, version=version, kind="rule",
                       content_json={"revision": version}, is_active=active)


def _case(session, *, two_jobs=False, optional=False):
    case = _new_claim_case(two_jobs=two_jobs)
    key = f"pricing_{case.suffix}"
    case.workflow.steps[0].inputs = [StepInput(key=key, source="context", required=False)]
    case.workflow.steps[1].inputs = [StepInput(key=key, source="context", required=not optional)]
    _seed_unclaimed_job(session, case)
    return case, key


def test_first_claim_pins_all_steps_once_and_successor_selects_its_own_versions(db_session):
    with db_session.begin():
        case, key = _case(db_session, two_jobs=True)
        db_session.add_all([_rule(key), _rule(key, 2, active=False), _rule(f"other_{case.suffix}")])
    assert _discover(db_session, case) is not None
    with db_session.begin():
        assert db_session.scalar(select(JobContext).where(JobContext.job_id == case.job_id)) is None
        claim = _claim(db_session, case)
        first, later = claim.state_data.jobs
        assert first.job_context_id is not None and later.job_context_id is None
        assert [i.version for i in StepInputRepository(db_session).context_items(first.job_context_id)] == [1]
    done, _ = _finish_steps(db_session, case, claim.state_version)
    with db_session.begin():
        _end(db_session, case, done.state_version)
        db_session.execute(update(ContextItem).where(ContextItem.key == key).values(is_active=ContextItem.version == 2))
        following = _claim(db_session, case.next_job(), done.state_version)
        prior, current = following.state_data.jobs
        assert prior.job_context_id == first.job_context_id
        assert current.job_context_id != prior.job_context_id
        assert [i.version for i in StepInputRepository(db_session).context_items(current.job_context_id)] == [2]
        assert [i.version for i in StepInputRepository(db_session).context_items(prior.job_context_id)] == [1]


@pytest.mark.parametrize("problem", ["missing", "inactive", "ambiguous", "orphan"])
def test_discovery_and_locked_claim_reject_unavailable_context(db_session, problem):
    with db_session.begin():
        case, key = _case(db_session)
        if problem != "missing":
            db_session.add(_rule(key))
    if problem != "missing":
        assert _discover(db_session, case) is not None
        with db_session.begin():
            if problem == "inactive":
                db_session.execute(update(ContextItem).where(ContextItem.key == key).values(is_active=False))
            elif problem == "ambiguous":
                db_session.add(_rule(key, 2))
            else:
                db_session.add(JobContext(job_id=case.job_id))
    assert _discover(db_session, case) is None
    _assert_rejected(db_session, case, lambda: _claim(db_session, case), "Job context")


def test_rollback_discards_context_and_claim_together(db_session):
    with db_session.begin():
        case, key = _case(db_session)
        db_session.add(_rule(key))
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="rollback"):
        with db_session.begin():
            context_id = _claim(db_session, case).state_data.jobs[0].job_context_id
            assert len(StepInputRepository(db_session).context_items(context_id)) == 1
            raise RuntimeError("rollback")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        assert db_session.get(JobContext, context_id) is None
        assert _claim(db_session, case).state_data.jobs[0].job_context_id != context_id


def test_missing_optional_input_stays_absent_after_repair(db_session):
    with db_session.begin():
        case, key = _case(db_session, optional=True)
        claim = _claim(db_session, case)
        context_id = claim.state_data.jobs[0].job_context_id
        assert context_id is not None
        _release(db_session, case, claim.state_version)
        db_session.add(_rule(key))
    assert _discover(db_session, case) is not None
    with db_session.begin():
        resumed = _resume(db_session, _next(case), case.attempt_id, claim.state_version)
        assert resumed.state_data.jobs[0].job_context_id == context_id
        assert StepInputRepository(db_session).context_items(context_id) == ()


@pytest.mark.parametrize("missing", [False, True])
def test_corrupt_pointer_cannot_trigger_reselection_on_resume(db_session, missing):
    with db_session.begin():
        case, key = _case(db_session)
        db_session.add(_rule(key))
        claim = _claim(db_session, case)
        _release(db_session, case, claim.state_version)
        data = claim.state_data.model_dump(mode="json")
        data["jobs"][0]["job_context_id"] = None if missing else str(uuid4())
        db_session.add(State(ticket_id=case.ticket_id, version=3, data=data))
    assert _discover(db_session, case) is None
    _assert_rejected(db_session, case, lambda: _resume(db_session, _next(case), case.attempt_id, 3), "Job context")


def test_app_role_cannot_rewrite_context_or_extend_a_committed_selection(db_session):
    with db_session.begin():
        case, key = _case(db_session)
        selected, other = _rule(key), _rule(key, 2, active=False)
        selected_id, other_id = selected.id, other.id
        db_session.add_all([selected, other])
        context_id = _claim(db_session, case).state_data.jobs[0].job_context_id
    for statement in (
        update(ContextItem).where(ContextItem.id == selected_id).values(content_json={"changed": True}),
        update(JobContext).where(JobContext.id == context_id).values(job_id=case.job_id),
        update(JobContextItem).where(JobContextItem.job_context_id == context_id).values(context_item_id=other_id),
        JobContextItem.__table__.insert().values(job_context_id=context_id, context_item_id=other_id),
    ):
        with pytest.raises(ProgrammingError) as error, db_session.begin():
            db_session.execute(statement)
        assert error.value.orig.sqlstate == "42501"
