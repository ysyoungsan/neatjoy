"""Retire guest Ticket access while preserving guest sessions and conversations.

Revision ID: f81ac9a2208e
Revises: c3be42f6a910
"""

import sqlalchemy as sa
from alembic import op

revision = "f81ac9a2208e"
down_revision = "c3be42f6a910"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep concurrent grants out between the empty-table check and the drop.
    op.execute("LOCK TABLE neatjoy.guest_ticket_access IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM neatjoy.guest_ticket_access) THEN
                RAISE EXCEPTION 'Cannot drop nonempty neatjoy.guest_ticket_access'
                    USING ERRCODE = '55000',
                          HINT = 'Review and preserve existing guest grants before removing the table.';
            END IF;
        END;
        $$
    """)
    op.drop_table("guest_ticket_access", schema="neatjoy")


def downgrade() -> None:
    # Restore only the guest grants from d63e2b117064. Payments are independent.
    op.create_table(
        "guest_ticket_access",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("ticket_id", sa.Uuid(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at", name="ck_guest_ticket_access_revoked_at",
        ),
        sa.ForeignKeyConstraint(["session_id"], ["neatjoy.sessions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["ticket_id"], ["neatjoy.tickets.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("session_id", "ticket_id", name="uq_guest_ticket_access_session_ticket"),
        schema="neatjoy",
    )
    op.create_index(
        "ix_neatjoy_guest_ticket_access_ticket_id", "guest_ticket_access", ["ticket_id"], schema="neatjoy",
    )
    op.execute("ALTER TABLE neatjoy.guest_ticket_access ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE neatjoy.guest_ticket_access FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.guest_ticket_access TO neatjoy_app")
    op.execute(
        "CREATE POLICY guest_ticket_access_backend_access ON neatjoy.guest_ticket_access "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE TRIGGER trg_guest_ticket_access_updated_at BEFORE UPDATE ON neatjoy.guest_ticket_access "
        "FOR EACH ROW EXECUTE FUNCTION neatjoy.set_updated_at()"
    )
