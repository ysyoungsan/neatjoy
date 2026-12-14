"""Create the customers table.

Revision ID: 9ae3802941cc
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "9ae3802941cc"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("name ~ '[^[:space:]]'", name="ck_customers_name_not_blank"),
        schema="public",
    )
    op.execute("ALTER TABLE public.customers ENABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE public.customers FROM PUBLIC, anon, authenticated, service_role")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE public.customers TO neatjoy_app")
    # Flask enforces the customer or owner scope for each request using this backend role.
    op.execute(
        "CREATE POLICY customers_backend_access ON public.customers "
        "TO neatjoy_app USING (true) WITH CHECK (true)"
    )


def downgrade() -> None:
    op.drop_table("customers", schema="public")
