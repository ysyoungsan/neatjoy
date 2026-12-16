"""Create customer sessions, conversations, messages, and payment methods.

Revision ID: be1832c6150f
Revises: f1a36d2c904e
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "be1832c6150f"
down_revision = "f1a36d2c904e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'sessions',
        sa.Column('session_type', sa.String(length=30), nullable=False),
        sa.Column('customer_id', sa.Uuid(), nullable=True),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "( session_type = 'guest' AND customer_id IS NULL ) OR ( session_type = "
            "'authenticated' AND customer_id IS NOT NULL )",
            name='ck_sessions_type_customer',
        ),
        sa.CheckConstraint('expires_at > created_at', name='ck_sessions_expiry'),
        sa.ForeignKeyConstraint(['customer_id'], ['neatjoy.customers.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash', name='uq_sessions_token_hash'),
        schema='neatjoy',
    )

    op.create_index('ix_neatjoy_sessions_customer_id', 'sessions', ['customer_id'], schema='neatjoy')

    op.create_index('ix_neatjoy_sessions_expires_at', 'sessions', ['expires_at'], schema='neatjoy')

    op.create_table(
        'conversations',
        sa.Column('guest_session_id', sa.Uuid(), nullable=True),
        sa.Column('customer_id', sa.Uuid(), nullable=True),
        sa.Column('status', sa.String(length=30), server_default=sa.text("'open'"), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('open', 'closed')", name='ck_conversations_status'),
        sa.CheckConstraint(
            '( guest_session_id IS NOT NULL AND customer_id IS NULL ) OR ( guest_session_id IS '
            'NULL AND customer_id IS NOT NULL )',
            name='ck_conversations_owner',
        ),
        sa.ForeignKeyConstraint(['customer_id'], ['neatjoy.customers.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['guest_session_id'], ['neatjoy.sessions.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_conversations_customer_id',
        'conversations',
        ['customer_id'],
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_conversations_guest_session_id',
        'conversations',
        ['guest_session_id'],
        schema='neatjoy',
    )

    op.create_table(
        'messages',
        sa.Column('conversation_id', sa.Uuid(), nullable=False),
        sa.Column('sequence_no', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=30), nullable=False),
        sa.Column('content_json', postgresql.JSONB(), nullable=False),
        sa.Column('client_message_key', sa.String(length=150), nullable=True),
        sa.Column('reply_to_message_id', sa.Uuid(), nullable=True),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("jsonb_typeof(content_json) = 'object'", name='ck_messages_content_json'),
        sa.CheckConstraint("role IN ('customer', 'assistant', 'system')", name='ck_messages_role'),
        sa.CheckConstraint('sequence_no >= 1', name='ck_messages_sequence_no'),
        sa.ForeignKeyConstraint(['conversation_id'], ['neatjoy.conversations.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(
            ['reply_to_message_id', 'conversation_id'],
            ['neatjoy.messages.id', 'neatjoy.messages.conversation_id'],
            name='fk_messages_reply_conversation',
            ondelete='RESTRICT',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('conversation_id', 'client_message_key', name='uq_messages_conversation_client_key'),
        sa.UniqueConstraint('conversation_id', 'sequence_no', name='uq_messages_conversation_sequence'),
        sa.UniqueConstraint('id', 'conversation_id', name='uq_messages_id_conversation'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_messages_reply_to_message_id',
        'messages',
        ['reply_to_message_id'],
        schema='neatjoy',
    )

    op.create_table(
        'payment_methods',
        sa.Column('customer_id', sa.Uuid(), nullable=False),
        sa.Column('provider', sa.String(length=50), nullable=False),
        sa.Column('provider_reference', sa.String(length=255), nullable=False),
        sa.Column('card_brand', sa.String(length=30), nullable=True),
        sa.Column('card_last4', sa.String(length=4), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['customer_id'], ['neatjoy.customers.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'provider_reference', name='uq_payment_methods_provider_reference'),
        schema='neatjoy',
    )

    op.create_index(
        'ix_neatjoy_payment_methods_customer_id',
        'payment_methods',
        ['customer_id'],
        schema='neatjoy',
    )

    for table in (
        "sessions",
        "conversations",
        "messages",
        "payment_methods",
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
    op.drop_table("payment_methods", schema="neatjoy")
    op.drop_table("messages", schema="neatjoy")
    op.drop_table("conversations", schema="neatjoy")
    op.drop_table("sessions", schema="neatjoy")
