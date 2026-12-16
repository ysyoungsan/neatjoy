"""Create the NeatJoy properties table.

Revision ID: 3adca46cd917
Revises: 8e402f7c9b61
"""

import sqlalchemy as sa
from alembic import op

revision = "3adca46cd917"
down_revision = "8e402f7c9b61"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "properties",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("street_address", sa.Text(), nullable=False),
        sa.Column("suburb", sa.Text(), nullable=False),
        sa.Column("postcode", sa.Text(), nullable=False),
        sa.Column("region", sa.Text(), nullable=False),
        sa.Column("country_code", sa.String(2), server_default=sa.text("'AU'"), nullable=False),
        sa.Column("timezone", sa.Text(), server_default=sa.text("'Australia/Sydney'"), nullable=False),
        sa.Column("access_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("street_address ~ '[^[:space:]]'", name="ck_properties_street_address_not_blank"),
        sa.CheckConstraint("suburb ~ '[^[:space:]]'", name="ck_properties_suburb_not_blank"),
        sa.CheckConstraint("postcode ~ '[^[:space:]]'", name="ck_properties_postcode_not_blank"),
        sa.CheckConstraint("region ~ '[^[:space:]]'", name="ck_properties_region_not_blank"),
        sa.CheckConstraint("country_code ~ '^[A-Z]{2}$'", name="ck_properties_country_code_format"),
        sa.CheckConstraint("country_code <> 'AU' OR postcode ~ '^[0-9]{4}$'", name="ck_properties_au_postcode_format"),
        sa.CheckConstraint("timezone ~ '[^[:space:]]'", name="ck_properties_timezone_not_blank"),
        schema="neatjoy",
    )
    op.execute("ALTER TABLE neatjoy.properties ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE neatjoy.properties FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE neatjoy.properties TO neatjoy_app")
    op.execute(
        "CREATE POLICY properties_backend_access ON neatjoy.properties "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )
    op.execute(
        "CREATE TRIGGER trg_properties_updated_at "
        "BEFORE UPDATE ON neatjoy.properties FOR EACH ROW "
        "EXECUTE FUNCTION neatjoy.set_updated_at()"
    )


def downgrade() -> None:
    op.drop_table("properties", schema="neatjoy")
