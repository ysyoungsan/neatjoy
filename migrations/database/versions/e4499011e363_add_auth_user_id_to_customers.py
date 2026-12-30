"""Link customers to a unique Supabase Auth user when verified.

Revision ID: e4499011e363
Revises: 09c2cb820639
"""

import sqlalchemy as sa
from alembic import op

revision = "e4499011e363"
down_revision = "09c2cb820639"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customers", sa.Column("auth_user_id", sa.Uuid(), nullable=True), schema="neatjoy")
    op.create_unique_constraint("uq_customers_auth_user_id", "customers", ["auth_user_id"], schema="neatjoy")


def downgrade() -> None:
    op.drop_constraint("uq_customers_auth_user_id", "customers", schema="neatjoy", type_="unique")
    op.drop_column("customers", "auth_user_id", schema="neatjoy")
