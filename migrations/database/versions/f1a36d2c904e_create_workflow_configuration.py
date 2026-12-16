"""Create ticket types, workflows, and context items.

Revision ID: f1a36d2c904e
Revises: a7c49e8d236b
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f1a36d2c904e"
down_revision = "a7c49e8d236b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'ticket_types',
        sa.Column('key', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=150), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('job_plan', postgresql.JSONB(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(job_plan) = 'object' AND job_plan ? 'jobs' AND "
            "jsonb_typeof(job_plan->'jobs') = 'array'",
            name='ck_ticket_types_job_plan',
        ),
        sa.CheckConstraint('version >= 1', name='ck_ticket_types_version'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key', 'version', name='uq_ticket_types_key_version'),
        schema='neatjoy',
    )

    op.create_index(
        'uq_ticket_types_active_key',
        'ticket_types',
        ['key'],
        unique=True,
        schema='neatjoy',
        postgresql_where=sa.text('is_active = true'),
    )

    op.create_table(
        'workflows',
        sa.Column('key', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=150), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('definition', postgresql.JSONB(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(definition) = 'object' AND definition ? 'steps' AND "
            "jsonb_typeof(definition->'steps') = 'array'",
            name='ck_workflows_definition',
        ),
        sa.CheckConstraint('version >= 1', name='ck_workflows_version'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key', 'version', name='uq_workflows_key_version'),
        schema='neatjoy',
    )

    op.create_table(
        'context_items',
        sa.Column('key', sa.String(length=100), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=50), nullable=False),
        sa.Column('content_json', postgresql.JSONB(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("jsonb_typeof(content_json) = 'object'", name='ck_context_items_content_json'),
        sa.CheckConstraint('version >= 1', name='ck_context_items_version'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key', 'version', name='uq_context_items_key_version'),
        schema='neatjoy',
    )

    for table in (
        "ticket_types",
        "workflows",
        "context_items",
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
    op.drop_table("context_items", schema="neatjoy")
    op.drop_table("workflows", schema="neatjoy")
    op.drop_table("ticket_types", schema="neatjoy")
