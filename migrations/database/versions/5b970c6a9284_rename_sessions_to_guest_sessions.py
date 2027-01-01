"""Restrict NeatJoy sessions to guests and preserve conversation ownership.

Revision ID: 5b970c6a9284
Revises: f81ac9a2208e
"""

import sqlalchemy as sa
from alembic import op

revision = "5b970c6a9284"
down_revision = "f81ac9a2208e"
branch_labels = None
depends_on = None


def _rename_sessions(old: str, new: str) -> None:
    # PostgreSQL keeps the Conversation FK, grants and RLS attached to the table.
    op.rename_table(old, new, schema="neatjoy")
    for previous, current in (
        (f"{old}_pkey", f"{new}_pkey"),
        (f"uq_{old}_token_hash", f"uq_{new}_token_hash"),
        (f"ck_{old}_expiry", f"ck_{new}_expiry"),
    ):
        op.execute(f"ALTER TABLE neatjoy.{new} RENAME CONSTRAINT {previous} TO {current}")
    op.execute(f"ALTER INDEX neatjoy.ix_neatjoy_{old}_expires_at RENAME TO ix_neatjoy_{new}_expires_at")
    op.execute(f"ALTER POLICY {old}_backend_access ON neatjoy.{new} RENAME TO {new}_backend_access")
    op.execute(f"ALTER TRIGGER trg_{old}_updated_at ON neatjoy.{new} RENAME TO trg_{new}_updated_at")


def upgrade() -> None:
    # Prevent a concurrent sign-in between checking the rows and dropping the columns.
    op.execute("LOCK TABLE neatjoy.sessions IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM neatjoy.sessions WHERE session_type <> 'guest') THEN
                RAISE EXCEPTION 'Cannot convert authenticated sessions to guest sessions'
                    USING ERRCODE = '55000',
                          HINT = 'Review existing authenticated sessions before retrying the migration.';
            END IF;
        END;
        $$
    """)
    # PostgreSQL also removes the type check, customer foreign key and customer index.
    op.drop_column("sessions", "session_type", schema="neatjoy")
    op.drop_column("sessions", "customer_id", schema="neatjoy")
    _rename_sessions("sessions", "guest_sessions")


def downgrade() -> None:
    _rename_sessions("guest_sessions", "sessions")
    op.add_column(
        "sessions", sa.Column("session_type", sa.String(30), nullable=False, server_default="guest"),
        schema="neatjoy",
    )
    op.alter_column("sessions", "session_type", server_default=None, schema="neatjoy")
    op.add_column(
        "sessions",
        sa.Column("customer_id", sa.Uuid(), sa.ForeignKey("neatjoy.customers.id", ondelete="RESTRICT")),
        schema="neatjoy",
    )
    op.create_index("ix_neatjoy_sessions_customer_id", "sessions", ["customer_id"], schema="neatjoy")
    op.create_check_constraint(
        "ck_sessions_type_customer",
        "sessions",
        "(session_type = 'guest' AND customer_id IS NULL) OR "
        "(session_type = 'authenticated' AND customer_id IS NOT NULL)",
        schema="neatjoy",
    )
