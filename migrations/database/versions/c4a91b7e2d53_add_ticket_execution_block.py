"""Add a durable execution block to tickets.

Revision ID: c4a91b7e2d53
Revises: 7e2f9c4a618d
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4a91b7e2d53"
down_revision = "7e2f9c4a618d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tickets",
        sa.Column("execution_block", postgresql.JSONB(none_as_null=True), nullable=True),
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_tickets_execution_block",
        "tickets",
        "execution_block IS NULL OR jsonb_typeof(execution_block) = 'object'",
        schema="neatjoy",
    )


def downgrade() -> None:
    op.drop_constraint("ck_tickets_execution_block", "tickets", type_="check", schema="neatjoy")
    op.drop_column("tickets", "execution_block", schema="neatjoy")
