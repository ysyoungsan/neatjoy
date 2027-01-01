"""Add the execution purpose to job attempts.

Revision ID: e6b82d9f3c10
Revises: c4a91b7e2d53
"""

import sqlalchemy as sa
from alembic import op

revision = "e6b82d9f3c10"
down_revision = "c4a91b7e2d53"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "job_attempts",
        sa.Column("purpose", sa.String(30), server_default=sa.text("'execution'"), nullable=False),
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_job_attempts_purpose",
        "job_attempts",
        "purpose IN ('execution', 'reconciliation')",
        schema="neatjoy",
    )


def downgrade() -> None:
    op.drop_constraint("ck_job_attempts_purpose", "job_attempts", type_="check", schema="neatjoy")
    op.drop_column("job_attempts", "purpose", schema="neatjoy")
