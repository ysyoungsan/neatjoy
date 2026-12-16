"""Create durable workflow execution tables.

Revision ID: 494d00e32a9c
Revises: 20ef9a54c681
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "494d00e32a9c"
down_revision = "20ef9a54c681"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'states',
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('data', postgresql.JSONB(), nullable=False),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("jsonb_typeof(data) = 'object'", name='ck_states_data'),
        sa.CheckConstraint('version >= 1', name='ck_states_version'),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('ticket_id', name='uq_states_ticket_id'),
        schema='neatjoy',
    )

    op.create_table(
        'jobs',
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('workflow_id', sa.Uuid(), nullable=False),
        sa.Column('name', sa.String(length=150), nullable=False),
        sa.Column('creation_key', sa.String(length=150), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['workflow_id'], ['neatjoy.workflows.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('ticket_id', 'creation_key', name='uq_jobs_ticket_creation_key'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_jobs_workflow_id', 'jobs', ['workflow_id'], schema='neatjoy')

    op.create_table(
        'job_contexts',
        sa.Column('job_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['neatjoy.jobs.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('job_id', name='uq_job_contexts_job_id'),
        schema='neatjoy',
    )

    op.create_table(
        'job_context_items',
        sa.Column('job_context_id', sa.Uuid(), nullable=False),
        sa.Column('context_item_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['context_item_id'], ['neatjoy.context_items.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['job_context_id'], ['neatjoy.job_contexts.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('job_context_id', 'context_item_id', name='uq_job_context_items_context_item'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_job_context_items_context_item_id',
        'job_context_items',
        ['context_item_id'],
        schema='neatjoy',
    )

    op.create_table(
        'job_attempts',
        sa.Column('job_id', sa.Uuid(), nullable=False),
        sa.Column('attempt_no', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('worker_id', sa.String(length=150), nullable=False),
        sa.Column('lease_token', sa.Uuid(), nullable=False),
        sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('error_json', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('attempt_no >= 1', name='ck_job_attempts_attempt_no'),
        sa.CheckConstraint(
            'ended_at IS NULL OR ended_at >= started_at',
            name='ck_job_attempts_execution_time',
        ),
        sa.ForeignKeyConstraint(['job_id'], ['neatjoy.jobs.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('job_id', 'attempt_no', name='uq_job_attempts_job_attempt_no'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_job_attempts_lease_expires_at',
        'job_attempts',
        ['lease_expires_at'],
        schema='neatjoy',
    )

    op.create_table(
        'step_runs',
        sa.Column('job_attempt_id', sa.Uuid(), nullable=False),
        sa.Column('step_key', sa.String(length=100), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('outcome', sa.String(length=100), nullable=True),
        sa.Column('operation_key', sa.String(length=150), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error_json', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('ended_at IS NULL OR ended_at >= started_at', name='ck_step_runs_execution_time'),
        sa.ForeignKeyConstraint(['job_attempt_id'], ['neatjoy.job_attempts.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_step_runs_job_attempt_id',
        'step_runs',
        ['job_attempt_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_step_runs_operation_key', 'step_runs', ['operation_key'], schema='neatjoy')

    op.create_table(
        'job_outputs',
        sa.Column('job_id', sa.Uuid(), nullable=False),
        sa.Column('produced_by_step_run_id', sa.Uuid(), nullable=False),
        sa.Column('key', sa.String(length=100), nullable=False),
        sa.Column('type', sa.String(length=30), nullable=False),
        sa.Column('value_json', postgresql.JSONB(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("type IN ('value', 'reference', 'file')", name='ck_job_outputs_type'),
        sa.ForeignKeyConstraint(['job_id'], ['neatjoy.jobs.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['produced_by_step_run_id'], ['neatjoy.step_runs.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_job_outputs_job_id', 'job_outputs', ['job_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_job_outputs_produced_by_step_run_id',
        'job_outputs',
        ['produced_by_step_run_id'],
        schema='neatjoy',
    )

    op.create_table(
        'approvals',
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('requested_by_step_run_id', sa.Uuid(), nullable=False),
        sa.Column('target_type', sa.String(length=50), nullable=False),
        sa.Column('target_id', sa.Uuid(), nullable=False),
        sa.Column('decision_maker', sa.String(length=50), nullable=False),
        sa.Column('decision', sa.String(length=30), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            'decided_at IS NULL OR decided_at >= requested_at',
            name='ck_approvals_decided_at',
        ),
        sa.CheckConstraint('expires_at IS NULL OR expires_at > requested_at', name='ck_approvals_expires_at'),
        sa.ForeignKeyConstraint(['requested_by_step_run_id'], ['neatjoy.step_runs.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_approvals_requested_by_step_run_id',
        'approvals',
        ['requested_by_step_run_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_approvals_ticket_id', 'approvals', ['ticket_id'], schema='neatjoy')

    op.create_table(
        'input_requests',
        sa.Column('step_run_id', sa.Uuid(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('response_json', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('status', sa.String(length=30), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('responded_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['step_run_id'], ['neatjoy.step_runs.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_input_requests_step_run_id',
        'input_requests',
        ['step_run_id'],
        schema='neatjoy',
    )

    for table in (
        "states",
        "jobs",
        "job_contexts",
        "job_context_items",
        "job_attempts",
        "step_runs",
        "job_outputs",
        "approvals",
        "input_requests",
    ):
        op.execute(f"ALTER TABLE neatjoy.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON TABLE neatjoy.{table} FROM PUBLIC, anon, authenticated, service_role")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.{table} TO neatjoy_app")
        op.execute(
            f"CREATE POLICY {table}_backend_access ON neatjoy.{table} "
            "TO neatjoy_app USING (true) WITH CHECK (true)"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_updated_at BEFORE UPDATE ON neatjoy.{table} "
            "FOR EACH ROW EXECUTE FUNCTION neatjoy.set_updated_at()"
        )


def downgrade() -> None:
    op.drop_table("input_requests", schema="neatjoy")
    op.drop_table("approvals", schema="neatjoy")
    op.drop_table("job_outputs", schema="neatjoy")
    op.drop_table("step_runs", schema="neatjoy")
    op.drop_table("job_attempts", schema="neatjoy")
    op.drop_table("job_context_items", schema="neatjoy")
    op.drop_table("job_contexts", schema="neatjoy")
    op.drop_table("jobs", schema="neatjoy")
    op.drop_table("states", schema="neatjoy")
