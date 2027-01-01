"""Enforce approval decisions and execution status consistency.

Revision ID: 7e2f9c4a618d
Revises: d63e2b117064
"""

from alembic import op

revision = "7e2f9c4a618d"
down_revision = "d63e2b117064"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_approvals_decision",
        "approvals",
        "decision IN ('pending', 'approved', 'declined')",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_approvals_decision_decided_at",
        "approvals",
        "(decision = 'pending' AND decided_at IS NULL) OR "
        "(decision <> 'pending' AND decided_at IS NOT NULL)",
        schema="neatjoy",
    )

    op.create_check_constraint(
        "ck_job_attempts_status",
        "job_attempts",
        "status IN ('running', 'completed', 'yielded', 'failed')",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_job_attempts_status_ended_at",
        "job_attempts",
        "(status = 'running' AND ended_at IS NULL) OR "
        "(status <> 'running' AND ended_at IS NOT NULL)",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_job_attempts_error_json",
        "job_attempts",
        "error_json IS NULL OR "
        "(status = 'failed' AND jsonb_typeof(error_json) = 'object')",
        schema="neatjoy",
    )

    op.create_check_constraint(
        "ck_step_runs_status",
        "step_runs",
        "status IN ('running', 'completed', 'yielded', 'failed')",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_step_runs_status_ended_at",
        "step_runs",
        "(status = 'running' AND ended_at IS NULL) OR "
        "(status <> 'running' AND ended_at IS NOT NULL)",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_step_runs_error_json",
        "step_runs",
        "error_json IS NULL OR "
        "(status = 'failed' AND jsonb_typeof(error_json) = 'object')",
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_step_runs_outcome",
        "step_runs",
        "outcome IS NULL OR status = 'completed'",
        schema="neatjoy",
    )


def downgrade() -> None:
    op.drop_constraint("ck_step_runs_outcome", "step_runs", type_="check", schema="neatjoy")
    op.drop_constraint("ck_step_runs_error_json", "step_runs", type_="check", schema="neatjoy")
    op.drop_constraint("ck_step_runs_status_ended_at", "step_runs", type_="check", schema="neatjoy")
    op.drop_constraint("ck_step_runs_status", "step_runs", type_="check", schema="neatjoy")
    op.drop_constraint("ck_job_attempts_error_json", "job_attempts", type_="check", schema="neatjoy")
    op.drop_constraint("ck_job_attempts_status_ended_at", "job_attempts", type_="check", schema="neatjoy")
    op.drop_constraint("ck_job_attempts_status", "job_attempts", type_="check", schema="neatjoy")
    op.drop_constraint("ck_approvals_decision_decided_at", "approvals", type_="check", schema="neatjoy")
    op.drop_constraint("ck_approvals_decision", "approvals", type_="check", schema="neatjoy")
