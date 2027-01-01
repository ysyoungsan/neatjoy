"""Record the recovery decision on a failed JobAttempt.

Revision ID: 2f5169d95e06
Revises: 52b9d7e4a603
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "2f5169d95e06"
down_revision = "52b9d7e4a603"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "job_attempts",
        sa.Column("recovery_json", postgresql.JSONB(none_as_null=True), nullable=True),
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_job_attempts_recovery_json",
        "job_attempts",
        "recovery_json IS NULL OR "
        "(status = 'failed' AND jsonb_typeof(recovery_json) = 'object')",
        schema="neatjoy",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_job_attempts_recovery_json", "job_attempts", type_="check", schema="neatjoy",
    )
    op.drop_column("job_attempts", "recovery_json", schema="neatjoy")
