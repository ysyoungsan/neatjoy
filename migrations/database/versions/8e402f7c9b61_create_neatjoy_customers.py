"""Create the NeatJoy schema and customers table.

Revision ID: 8e402f7c9b61
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "8e402f7c9b61"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA neatjoy")
    op.execute("REVOKE ALL ON SCHEMA neatjoy FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT USAGE ON SCHEMA neatjoy TO neatjoy_app")

    op.create_table(
        "customers",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name="ck_customers_name_not_blank"),
        schema="neatjoy",
    )
    op.create_index(
        "uq_customers_email_ci", "customers", [sa.text("lower(email)")], unique=True, schema="neatjoy"
    )
    op.execute("ALTER TABLE neatjoy.customers ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE neatjoy.customers FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.customers TO neatjoy_app")
    # Flask enforces customer and owner access for requests using this role.
    op.execute(
        "CREATE POLICY customers_backend_access ON neatjoy.customers "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )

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
    op.drop_table("customers", schema="neatjoy")
    op.execute("DROP FUNCTION neatjoy.set_updated_at()")
    op.execute("DROP SCHEMA neatjoy")
