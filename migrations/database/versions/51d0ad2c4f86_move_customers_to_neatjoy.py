"""Move customers into the NeatJoy schema and maintain updated_at in PostgreSQL.

Revision ID: 51d0ad2c4f86
Revises: 9ae3802941cc
"""

from alembic import op

revision = "51d0ad2c4f86"
down_revision = "9ae3802941cc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA neatjoy")
    op.execute("REVOKE ALL ON SCHEMA neatjoy FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT USAGE ON SCHEMA neatjoy TO neatjoy_app")
    op.execute("ALTER TABLE public.customers SET SCHEMA neatjoy")
    op.execute(
        """
        CREATE FUNCTION neatjoy.set_updated_at()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            NEW.updated_at := pg_catalog.statement_timestamp();
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION neatjoy.set_updated_at() "
        "FROM PUBLIC, anon, authenticated, service_role"
    )
    op.execute(
        "CREATE TRIGGER trg_customers_updated_at "
        "BEFORE UPDATE ON neatjoy.customers FOR EACH ROW "
        "EXECUTE FUNCTION neatjoy.set_updated_at()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_customers_updated_at ON neatjoy.customers")
    op.execute("DROP FUNCTION neatjoy.set_updated_at()")
    op.execute("ALTER TABLE neatjoy.customers SET SCHEMA public")
    op.execute("DROP SCHEMA neatjoy")
