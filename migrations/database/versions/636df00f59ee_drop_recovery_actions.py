"""Retire the legacy recovery action table.

Revision ID: 636df00f59ee
Revises: 8482c6e65778
"""

import sqlalchemy as sa
from alembic import op

revision = "636df00f59ee"
down_revision = "8482c6e65778"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Take the DROP lock before checking so a last-minute write cannot be lost.
    op.execute("LOCK TABLE neatjoy.recovery_actions IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM neatjoy.recovery_actions) THEN
                RAISE EXCEPTION 'Cannot drop nonempty neatjoy.recovery_actions'
                    USING ERRCODE = '55000',
                          HINT = 'Transfer pending work and preserve retry counts and reconciliation history before retiring the rows.';
            END IF;
        END;
        $$
        """
    )
    op.drop_table("recovery_actions", schema="neatjoy")


def downgrade() -> None:
    # Restore the schema from 52b9d7e4a603, including its original claim_retry kind.
    op.create_table(
        "recovery_actions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("step_key", sa.String(100), nullable=False),
        sa.Column("execution_block_id", sa.Uuid(), nullable=False),
        sa.Column("source_job_attempt_id", sa.Uuid(), nullable=False),
        sa.Column("source_step_run_id", sa.Uuid(), nullable=True),
        sa.Column("target_job_attempt_id", sa.Uuid(), nullable=True),
        sa.Column("target_step_run_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("authorised_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["neatjoy.jobs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_job_attempt_id"], ["neatjoy.job_attempts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_step_run_id"], ["neatjoy.step_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["target_job_attempt_id"], ["neatjoy.job_attempts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["target_step_run_id"], ["neatjoy.step_runs.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("execution_block_id", name="uq_recovery_actions_execution_block_id"),
        sa.UniqueConstraint("target_job_attempt_id", name="uq_recovery_actions_target_job_attempt_id"),
        sa.UniqueConstraint("target_step_run_id", name="uq_recovery_actions_target_step_run_id"),
        sa.CheckConstraint(
            "kind IN ('claim_retry', 'step_retry', 'reconciliation')",
            name="ck_recovery_actions_kind",
        ),
        sa.CheckConstraint("step_key ~ '^[A-Za-z_][A-Za-z0-9_]*$'", name="ck_recovery_actions_step_key"),
        sa.CheckConstraint("not_before >= created_at", name="ck_recovery_actions_schedule_time"),
        sa.CheckConstraint(
            "authorised_at IS NULL OR authorised_at >= not_before",
            name="ck_recovery_actions_authorisation_time",
        ),
        sa.CheckConstraint(
            "cancelled_at IS NULL OR cancelled_at >= created_at",
            name="ck_recovery_actions_cancellation_time",
        ),
        sa.CheckConstraint(
            "authorised_at IS NULL OR cancelled_at IS NULL",
            name="ck_recovery_actions_lifecycle",
        ),
        sa.CheckConstraint(
            "(kind = 'claim_retry' AND source_step_run_id IS NULL) OR "
            "(kind <> 'claim_retry' AND source_step_run_id IS NOT NULL)",
            name="ck_recovery_actions_source_scope",
        ),
        sa.CheckConstraint(
            "(authorised_at IS NULL AND target_job_attempt_id IS NULL "
            "AND target_step_run_id IS NULL) OR "
            "(authorised_at IS NOT NULL AND target_job_attempt_id IS NOT NULL AND "
            "((kind = 'claim_retry' AND target_step_run_id IS NULL) OR "
            "(kind <> 'claim_retry' AND target_step_run_id IS NOT NULL)))",
            name="ck_recovery_actions_target_scope",
        ),
        sa.CheckConstraint(
            "target_job_attempt_id IS NULL OR source_job_attempt_id <> target_job_attempt_id",
            name="ck_recovery_actions_distinct_attempts",
        ),
        sa.CheckConstraint(
            "target_step_run_id IS NULL OR source_step_run_id <> target_step_run_id",
            name="ck_recovery_actions_distinct_runs",
        ),
        schema="neatjoy",
    )
    op.create_index(
        "ix_recovery_actions_authorised_budget",
        "recovery_actions",
        ["job_id", "kind", "step_key"],
        schema="neatjoy",
        postgresql_where=sa.text("authorised_at IS NOT NULL"),
    )
    op.create_index(
        "ix_recovery_actions_pending_due",
        "recovery_actions",
        ["not_before"],
        schema="neatjoy",
        postgresql_where=sa.text("authorised_at IS NULL AND cancelled_at IS NULL"),
    )
    op.execute("ALTER TABLE neatjoy.recovery_actions ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE neatjoy.recovery_actions FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.recovery_actions TO neatjoy_app")
    op.execute(
        "CREATE POLICY recovery_actions_backend_access ON neatjoy.recovery_actions "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )
