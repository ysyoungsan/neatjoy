"""Store immutable State snapshots in version order per Ticket.

Revision ID: 3472726fb279
Revises: 2f5169d95e06
"""

import sqlalchemy as sa
from alembic import op

revision = "3472726fb279"
down_revision = "2f5169d95e06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A legacy Ticket may already be at version N. Keep its ID, version,
    # creation time and data intact. Its next snapshot must be N + 1.
    op.drop_constraint("uq_states_ticket_id", "states", type_="unique", schema="neatjoy")
    op.create_unique_constraint(
        "uq_states_ticket_version", "states", ["ticket_id", "version"], schema="neatjoy",
    )
    op.execute("DROP TRIGGER trg_states_updated_at ON neatjoy.states")
    op.drop_column("states", "updated_at", schema="neatjoy")
    op.execute("REVOKE UPDATE ON TABLE neatjoy.states FROM neatjoy_app")

    op.execute(
        """
        CREATE FUNCTION neatjoy.guard_state_snapshot()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            current_version integer;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'State snapshots are immutable' USING ERRCODE = '55000';
            END IF;

            -- Serialise writers even when the Ticket has no snapshots yet.
            PERFORM 1 FROM neatjoy.tickets WHERE id = NEW.ticket_id FOR UPDATE;
            SELECT version INTO current_version
            FROM neatjoy.states
            WHERE ticket_id = NEW.ticket_id
            ORDER BY version DESC
            LIMIT 1;

            -- Leave duplicate versions to the unique constraint. Reject gaps
            -- and backfills below a migrated Ticket's first retained version.
            IF NEW.version <> COALESCE(current_version, 0)::bigint + 1
               AND NOT EXISTS (
                   SELECT 1 FROM neatjoy.states
                   WHERE ticket_id = NEW.ticket_id AND version = NEW.version
               ) THEN
                RAISE EXCEPTION 'Expected State version %, received %',
                    COALESCE(current_version, 0)::bigint + 1, NEW.version
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION neatjoy.guard_state_snapshot() "
        "FROM PUBLIC, anon, authenticated, service_role"
    )
    op.execute(
        "CREATE TRIGGER trg_states_next_version BEFORE INSERT ON neatjoy.states "
        "FOR EACH ROW EXECUTE FUNCTION neatjoy.guard_state_snapshot()"
    )
    op.execute(
        "CREATE TRIGGER trg_states_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON neatjoy.states "
        "FOR EACH STATEMENT EXECUTE FUNCTION neatjoy.guard_state_snapshot()"
    )


def downgrade() -> None:
    # Restore single-row uniqueness first. If any Ticket has history this
    # fails before any protections are removed, without discarding snapshots.
    op.create_unique_constraint("uq_states_ticket_id", "states", ["ticket_id"], schema="neatjoy")
    op.drop_constraint("uq_states_ticket_version", "states", type_="unique", schema="neatjoy")
    op.execute("DROP TRIGGER trg_states_immutable ON neatjoy.states")
    op.execute("DROP TRIGGER trg_states_next_version ON neatjoy.states")
    op.execute("DROP FUNCTION neatjoy.guard_state_snapshot()")

    op.add_column(
        "states",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        schema="neatjoy",
    )
    op.execute("UPDATE neatjoy.states SET updated_at = created_at")
    op.execute(
        "CREATE TRIGGER trg_states_updated_at BEFORE UPDATE ON neatjoy.states "
        "FOR EACH ROW EXECUTE FUNCTION neatjoy.set_updated_at()"
    )
    op.execute("GRANT UPDATE ON TABLE neatjoy.states TO neatjoy_app")
