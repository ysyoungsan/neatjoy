"""Lease ownership and interrupted execution against migrated PostgreSQL."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from backend_core.db.models import JobAttempt, State, StepRun
from backend_core.repositories.job_attempt import JobAttemptRepository
from backend_core.schemas.recovery_resolution import RecoveryResolution
from flows.job_flow import JobFlow
from services.job_recovery import JobRecoveryService

if __package__:
    from .test_execution_constraints import constraint_step_run_id
    from .test_step_run_integration import seeded_job
else:
    from test_execution_constraints import constraint_step_run_id
    from test_step_run_integration import seeded_job


def test_lease_renewal_requires_current_token(db_session, seeded_job):
    job = seeded_job
    repository = JobAttemptRepository(db_session)
    scope = dict(ticket_id=job.ticket_id, job_id=job.job_id,
                 job_attempt_id=job.attempt_id, lease_duration_seconds=600)
    with pytest.raises(ValueError, match="Invalid lease token"):
        with db_session.begin():
            repository.renew_lease(**scope, lease_token=uuid4())

    with db_session.begin():
        expiry = db_session.get(JobAttempt, job.attempt_id).lease_expires_at
        renewed = repository.renew_lease(**scope, lease_token=job.lease_token)
        assert renewed > expiry
    with db_session.begin():
        assert db_session.get(JobAttempt, job.attempt_id).lease_expires_at == renewed


@pytest.mark.parametrize("during_step", [False, True], ids=["before_step", "during_step"])
def test_expiry_only_blocks_an_interrupted_step(db_session, seeded_job, during_step, request):
    job = seeded_job
    service = JobRecoveryService(db_session, JobFlow().determine_eligible_step)
    run_id = request.getfixturevalue("constraint_step_run_id") if during_step else None
    version = 2 if during_step else 1
    with db_session.begin():
        if during_step:
            data = job.initial_state.model_dump(mode="json")
            data["jobs"][0]["steps"][0].update(status="running", step_run_id=str(run_id))
            db_session.add(State(ticket_id=job.ticket_id, version=version, data=data))
        attempt = db_session.get(JobAttempt, job.attempt_id)
        attempt.lease_expires_at = db_session.scalar(select(func.clock_timestamp()))

    close = (service.finalise_expired_attempt_with_running_step if during_step
             else service.finalise_expired_attempt_without_running_step)
    with db_session.begin():
        close(ticket_id=job.ticket_id, job_attempt_id=job.attempt_id, expected_state_version=version)

    with db_session.begin():
        finding = service.assess(job.ticket_id)
        attempt = db_session.scalars(select(JobAttempt).where(JobAttempt.job_id == job.job_id)).one()
        assert attempt.id == job.attempt_id and attempt.status == "failed"
        assert attempt.error_json["code"] == "lease_expired"
        if during_step:
            assert finding.disposition == "execution_blocked"
            assert finding.block.policy == "manual"
            assert finding.block.source_step_run_id == run_id
            assert attempt.recovery_json is None
        else:
            assert finding.disposition == "recovery_not_required"
            assert RecoveryResolution.model_validate(attempt.recovery_json) == RecoveryResolution(
                resolution="expired_ownership_released", resolved_by="system", resolved_at=attempt.ended_at,
            )
        runs = db_session.execute(
            select(StepRun.id, StepRun.status).where(StepRun.job_attempt_id == job.attempt_id)
        ).all()
        assert runs == ([(run_id, "failed")] if during_step else [])
        assert db_session.scalar(
            select(func.max(State.version)).where(State.ticket_id == job.ticket_id)
        ) == version


def test_expiry_after_saved_wait_only_closes_attempt(db_session, seeded_job, constraint_step_run_id):
    job = seeded_job
    service = JobRecoveryService(db_session, JobFlow().determine_eligible_step)
    data = job.initial_state.model_dump(mode="json")
    data["jobs"][0]["status"] = "waiting"
    data["jobs"][0]["steps"][0].update(status="waiting", step_run_id=str(constraint_step_run_id))
    with db_session.begin():
        now = db_session.scalar(select(func.clock_timestamp()))
        run = db_session.get(StepRun, constraint_step_run_id)
        run.status, run.ended_at = "yielded", now
        db_session.get(JobAttempt, job.attempt_id).lease_expires_at = now
        db_session.add(State(ticket_id=job.ticket_id, version=2, data=data))

    with db_session.begin():
        service.finalise_pending_attempt(
            ticket_id=job.ticket_id, job_attempt_id=job.attempt_id, expected_state_version=2,
        )

    with db_session.begin():
        assert service.assess(job.ticket_id).disposition == "recovery_not_required"
        attempt = db_session.get(JobAttempt, job.attempt_id)
        assert attempt.status == "failed"
        assert attempt.recovery_json["resolution"] == "expired_ownership_released"
        assert db_session.get(StepRun, constraint_step_run_id).status == "yielded"
        latest = db_session.scalar(
            select(State).where(State.ticket_id == job.ticket_id).order_by(State.version.desc()).limit(1)
        )
        assert (latest.version, latest.data) == (2, data)
