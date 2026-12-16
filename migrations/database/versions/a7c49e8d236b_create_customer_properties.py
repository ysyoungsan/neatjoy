"""Create the NeatJoy customer-property association table.

Revision ID: a7c49e8d236b
Revises: 3adca46cd917
"""

import sqlalchemy as sa
from alembic import op

revision = "a7c49e8d236b"
down_revision = "3adca46cd917"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customer_properties",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("property_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["neatjoy.customers.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["property_id"], ["neatjoy.properties.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("customer_id", "property_id", name="uq_customer_properties_customer_property"),
        sa.CheckConstraint("role ~ '[^[:space:]]'", name="ck_customer_properties_role_not_blank"),
        schema="neatjoy",
    )
    op.create_index(
        "ix_neatjoy_customer_properties_property_id", "customer_properties", ["property_id"], schema="neatjoy"
    )
    op.execute("ALTER TABLE neatjoy.customer_properties ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE neatjoy.customer_properties FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.customer_properties TO neatjoy_app")
    op.execute(
        "CREATE POLICY customer_properties_backend_access ON neatjoy.customer_properties "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE TRIGGER trg_customer_properties_updated_at "
        "BEFORE UPDATE ON neatjoy.customer_properties FOR EACH ROW "
        "EXECUTE FUNCTION neatjoy.set_updated_at()"
    )


def downgrade() -> None:
    op.drop_table("customer_properties", schema="neatjoy")
