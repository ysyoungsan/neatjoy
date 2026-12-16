"""Create tickets, quotes, bookings, recurrence, and customer feedback.

Revision ID: 20ef9a54c681
Revises: be1832c6150f
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20ef9a54c681"
down_revision = "be1832c6150f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'tickets',
        sa.Column('ticket_type_id', sa.Uuid(), nullable=False),
        sa.Column('customer_property_id', sa.Uuid(), nullable=True),
        sa.Column('complaint_id', sa.Uuid(), nullable=True),
        sa.Column('feedback_id', sa.Uuid(), nullable=True),
        sa.Column('target_appointment_id', sa.Uuid(), nullable=True),
        sa.Column('target_recurring_service_id', sa.Uuid(), nullable=True),
        sa.Column('origin_conversation_id', sa.Uuid(), nullable=True),
        sa.Column('request_json', postgresql.JSONB(), nullable=False),
        sa.Column('request_key', sa.String(length=150), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("jsonb_typeof(request_json) = 'object'", name='ck_tickets_request_json'),
        sa.CheckConstraint(
            'complaint_id IS NULL OR customer_property_id IS NOT NULL',
            name='ck_tickets_complaint_customer_property',
        ),
        sa.CheckConstraint(
            'feedback_id IS NULL OR customer_property_id IS NOT NULL',
            name='ck_tickets_feedback_customer_property',
        ),
        sa.ForeignKeyConstraint(
            ['customer_property_id'],
            ['neatjoy.customer_properties.id'],
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['origin_conversation_id'],
            ['neatjoy.conversations.id'],
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(['ticket_type_id'], ['neatjoy.ticket_types.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('request_key', name='uq_tickets_request_key'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_tickets_complaint_id', 'tickets', ['complaint_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_tickets_customer_property_id',
        'tickets',
        ['customer_property_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_tickets_feedback_id', 'tickets', ['feedback_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_tickets_origin_conversation_id',
        'tickets',
        ['origin_conversation_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_tickets_target_appointment_id',
        'tickets',
        ['target_appointment_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_tickets_target_recurring_service_id',
        'tickets',
        ['target_recurring_service_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_tickets_ticket_type_id', 'tickets', ['ticket_type_id'], schema='neatjoy')

    op.create_table(
        'quotes',
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('supersedes_quote_id', sa.Uuid(), nullable=True),
        sa.Column('scope_json', postgresql.JSONB(), nullable=False),
        sa.Column('terms_json', postgresql.JSONB(), nullable=False),
        sa.Column('total_minor', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("jsonb_typeof(scope_json) = 'object'", name='ck_quotes_scope_json'),
        sa.CheckConstraint("jsonb_typeof(terms_json) = 'object'", name='ck_quotes_terms_json'),
        sa.CheckConstraint('revision >= 1', name='ck_quotes_revision'),
        sa.CheckConstraint('total_minor >= 0', name='ck_quotes_total_minor'),
        sa.ForeignKeyConstraint(['supersedes_quote_id'], ['neatjoy.quotes.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('ticket_id', 'revision', name='uq_quotes_ticket_revision'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_quotes_supersedes_quote_id',
        'quotes',
        ['supersedes_quote_id'],
        schema='neatjoy',
    )

    op.create_table(
        'recurring_services',
        sa.Column('customer_property_id', sa.Uuid(), nullable=False),
        sa.Column('created_by_ticket_id', sa.Uuid(), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['created_by_ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['customer_property_id'],
            ['neatjoy.customer_properties.id'],
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('created_by_ticket_id', name='uq_recurring_services_created_by_ticket'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_recurring_services_customer_property_id',
        'recurring_services',
        ['customer_property_id'],
        schema='neatjoy',
    )

    op.create_table(
        'recurring_service_revisions',
        sa.Column('recurring_service_id', sa.Uuid(), nullable=False),
        sa.Column('created_by_ticket_id', sa.Uuid(), nullable=False),
        sa.Column('quote_id', sa.Uuid(), nullable=False),
        sa.Column('payment_method_id', sa.Uuid(), nullable=True),
        sa.Column('effective_from', sa.Date(), nullable=False),
        sa.Column('effective_to', sa.Date(), nullable=True),
        sa.Column('schedule_json', postgresql.JSONB(), nullable=False),
        sa.Column('scope_json', postgresql.JSONB(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(schedule_json) = 'object'",
            name='ck_recurring_service_revisions_schedule_json',
        ),
        sa.CheckConstraint(
            "jsonb_typeof(scope_json) = 'object'",
            name='ck_recurring_service_revisions_scope_json',
        ),
        sa.CheckConstraint(
            'effective_to IS NULL OR effective_to > effective_from',
            name='ck_recurring_service_revisions_effective_dates',
        ),
        sa.ForeignKeyConstraint(['created_by_ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['payment_method_id'], ['neatjoy.payment_methods.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['quote_id'], ['neatjoy.quotes.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['recurring_service_id'],
            ['neatjoy.recurring_services.id'],
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('id', 'recurring_service_id', name='uq_recurring_service_revisions_service_id'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_recurring_service_revisions_created_by_ticket_id',
        'recurring_service_revisions',
        ['created_by_ticket_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_recurring_service_revisions_payment_method_id',
        'recurring_service_revisions',
        ['payment_method_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_recurring_service_revisions_quote_id',
        'recurring_service_revisions',
        ['quote_id'],
        schema='neatjoy',
    )

    op.create_table(
        'appointments',
        sa.Column('ticket_id', sa.Uuid(), nullable=False),
        sa.Column('quote_id', sa.Uuid(), nullable=False),
        sa.Column('recurring_service_id', sa.Uuid(), nullable=True),
        sa.Column('recurring_service_revision_id', sa.Uuid(), nullable=True),
        sa.Column('payment_method_id', sa.Uuid(), nullable=True),
        sa.Column('occurrence_key', sa.String(length=150), nullable=True),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ends_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('hold_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            '( recurring_service_id IS NULL AND occurrence_key IS NULL ) OR ( '
            'recurring_service_id IS NOT NULL AND occurrence_key IS NOT NULL )',
            name='ck_appointments_occurrence_key',
        ),
        sa.CheckConstraint(
            '( recurring_service_id IS NULL AND recurring_service_revision_id IS NULL ) OR ( '
            'recurring_service_id IS NOT NULL AND recurring_service_revision_id IS NOT NULL )',
            name='ck_appointments_recurring_references',
        ),
        sa.CheckConstraint('ends_at > starts_at', name='ck_appointments_schedule'),
        sa.ForeignKeyConstraint(['payment_method_id'], ['neatjoy.payment_methods.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['quote_id'], ['neatjoy.quotes.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['recurring_service_id'],
            ['neatjoy.recurring_services.id'],
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['recurring_service_revision_id'],
            ['neatjoy.recurring_service_revisions.id'],
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(['ticket_id'], ['neatjoy.tickets.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('recurring_service_id', 'occurrence_key', name='uq_appointments_service_occurrence'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_appointments_payment_method_id',
        'appointments',
        ['payment_method_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_appointments_quote_id', 'appointments', ['quote_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_appointments_recurring_service_revision_id',
        'appointments',
        ['recurring_service_revision_id'],
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_appointments_starts_at', 'appointments', ['starts_at'], schema='neatjoy')

    op.create_index('ix_neatjoy_appointments_ticket_id', 'appointments', ['ticket_id'], schema='neatjoy')

    op.create_index(
        'uq_appointments_one_off_ticket',
        'appointments',
        ['ticket_id'],
        unique=True,
        schema='neatjoy',
        postgresql_where=sa.text('recurring_service_id IS NULL'),
    )

    op.create_table(
        'complaints',
        sa.Column('customer_property_id', sa.Uuid(), nullable=False),
        sa.Column('appointment_id', sa.Uuid(), nullable=True),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['appointment_id'], ['neatjoy.appointments.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['customer_property_id'],
            ['neatjoy.customer_properties.id'],
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('id', 'customer_property_id', name='uq_complaints_id_customer_property'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_complaints_appointment_id',
        'complaints',
        ['appointment_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_complaints_customer_property_id',
        'complaints',
        ['customer_property_id'],
        schema='neatjoy',
    )

    op.create_table(
        'feedback',
        sa.Column('customer_property_id', sa.Uuid(), nullable=False),
        sa.Column('appointment_id', sa.Uuid(), nullable=True),
        sa.Column('rating', sa.Integer(), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "rating IS NOT NULL OR (comment IS NOT NULL AND btrim(comment) <> '')",
            name='ck_feedback_content',
        ),
        sa.CheckConstraint('rating IS NULL OR rating BETWEEN 1 AND 5', name='ck_feedback_rating'),
        sa.ForeignKeyConstraint(['appointment_id'], ['neatjoy.appointments.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['customer_property_id'],
            ['neatjoy.customer_properties.id'],
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('id', 'customer_property_id', name='uq_feedback_id_customer_property'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_feedback_appointment_id', 'feedback', ['appointment_id'], schema='neatjoy')

    op.create_index(
        'ix_neatjoy_feedback_customer_property_id',
        'feedback',
        ['customer_property_id'],
        schema='neatjoy',
    )

    # Add the reverse ticket links after all their target tables exist.

    op.create_foreign_key(
        'fk_tickets_complaint_customer_property',
        'tickets',
        'complaints',
        ['complaint_id', 'customer_property_id'],
        ['id', 'customer_property_id'],
        source_schema='neatjoy',
        referent_schema='neatjoy',
        ondelete='RESTRICT',
    )

    op.create_foreign_key(
        'fk_tickets_feedback_customer_property',
        'tickets',
        'feedback',
        ['feedback_id', 'customer_property_id'],
        ['id', 'customer_property_id'],
        source_schema='neatjoy',
        referent_schema='neatjoy',
        ondelete='RESTRICT',
    )

    op.create_foreign_key(
        'fk_tickets_target_appointment',
        'tickets',
        'appointments',
        ['target_appointment_id'],
        ['id'],
        source_schema='neatjoy',
        referent_schema='neatjoy',
        ondelete='RESTRICT',
    )

    op.create_foreign_key(
        'fk_tickets_target_recurring_service',
        'tickets',
        'recurring_services',
        ['target_recurring_service_id'],
        ['id'],
        source_schema='neatjoy',
        referent_schema='neatjoy',
        ondelete='RESTRICT',
    )

    for table in (
        "tickets",
        "quotes",
        "recurring_services",
        "recurring_service_revisions",
        "appointments",
        "complaints",
        "feedback",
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
    op.drop_constraint("fk_tickets_target_recurring_service", "tickets", schema="neatjoy", type_="foreignkey")
    op.drop_constraint("fk_tickets_target_appointment", "tickets", schema="neatjoy", type_="foreignkey")
    op.drop_constraint("fk_tickets_feedback_customer_property", "tickets", schema="neatjoy", type_="foreignkey")
    op.drop_constraint("fk_tickets_complaint_customer_property", "tickets", schema="neatjoy", type_="foreignkey")
    op.drop_table("feedback", schema="neatjoy")
    op.drop_table("complaints", schema="neatjoy")
    op.drop_table("appointments", schema="neatjoy")
    op.drop_table("recurring_service_revisions", schema="neatjoy")
    op.drop_table("recurring_services", schema="neatjoy")
    op.drop_table("quotes", schema="neatjoy")
    op.drop_table("tickets", schema="neatjoy")
