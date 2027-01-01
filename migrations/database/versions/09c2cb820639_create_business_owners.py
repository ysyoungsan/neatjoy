"""Create manually provisioned business owners.

Revision ID: 09c2cb820639
Revises: 5b970c6a9284
"""

import sqlalchemy as sa
from alembic import op

revision = "09c2cb820639"
down_revision = "5b970c6a9284"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "business_owners",
        sa.Column("auth_user_id", sa.Uuid(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("auth_user_id", name="uq_business_owners_auth_user_id"),
        schema="neatjoy",
    )
    op.execute("ALTER TABLE neatjoy.business_owners ENABLE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON TABLE neatjoy.business_owners "
        "FROM PUBLIC, anon, authenticated, service_role, neatjoy_app"
    )
    # The runtime can verify active owners but cannot grant owner access.
    op.execute("GRANT SELECT ON TABLE neatjoy.business_owners TO neatjoy_app")
    op.execute(
        "CREATE POLICY business_owners_backend_access ON neatjoy.business_owners "
        "FOR SELECT TO neatjoy_app USING (is_active)"
    )
    op.execute(
        "CREATE TRIGGER trg_business_owners_updated_at BEFORE UPDATE ON neatjoy.business_owners "
        "FOR EACH ROW EXECUTE FUNCTION neatjoy.set_updated_at()"
    )


def downgrade() -> None:
    op.drop_table("business_owners", schema="neatjoy")
