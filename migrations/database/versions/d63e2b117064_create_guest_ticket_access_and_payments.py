"""Create guest ticket grants and appointment payments.

Revision ID: d63e2b117064
Revises: 494d00e32a9c
"""

import sqlalchemy as sa
from alembic import op

revision = "d63e2b117064"
down_revision = "494d00e32a9c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'guest_ticket_access',
        sa.Column('session_id', sa.Uuid(), nullable=False),
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            'revoked_at IS NULL OR revoked_at >= created_at',
            name='ck_guest_ticket_access_revoked_at',
        ),
        sa.ForeignKeyConstraint(['session_id'], ['neatjoy.sessions.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('session_id', 'ticket_id', name='uq_guest_ticket_access_session_ticket'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_guest_ticket_access_ticket_id',
        'guest_ticket_access',
        ['ticket_id'],
        schema='neatjoy',
    )

    op.create_table(
        'payments',
        sa.Column('appointment_id', sa.Uuid(), nullable=False),
        sa.Column('payment_method_id', sa.Uuid(), nullable=True),
        sa.Column('provider', sa.String(length=50), nullable=False),
        sa.Column('provider_reference', sa.String(length=255), nullable=True),
        sa.Column('amount_minor', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('purpose', sa.String(length=30), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('idempotency_key', sa.String(length=150), nullable=False),
        sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('amount_minor > 0', name='ck_payments_amount_minor'),
        sa.ForeignKeyConstraint(['appointment_id'], ['neatjoy.appointments.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['payment_method_id'], ['neatjoy.payment_methods.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('idempotency_key', name='uq_payments_idempotency_key'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_payments_appointment_id', 'payments', ['appointment_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_payments_payment_method_id',
        'payments',
        ['payment_method_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_payments_provider_reference',
        'payments',
        ['provider', 'provider_reference'],
        schema='neatjoy',
    )

    for table in (
        "guest_ticket_access",
        "payments",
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
    op.drop_table("payments", schema="neatjoy")
    op.drop_table("guest_ticket_access", schema="neatjoy")
