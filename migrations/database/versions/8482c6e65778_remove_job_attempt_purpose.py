"""Remove the execution purpose from job attempts.

Revision ID: 8482c6e65778
Revises: 3472726fb279
"""

import sqlalchemy as sa
from alembic import op

revision = "8482c6e65778"
down_revision = "3472726fb279"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_job_attempts_purpose", "job_attempts", type_="check", schema="neatjoy")
    op.drop_column("job_attempts", "purpose", schema="neatjoy")


def downgrade() -> None:
    op.add_column(
        "job_attempts",
        sa.Column("purpose", sa.String(30), server_default=sa.text("'execution'"), nullable=False),
        schema="neatjoy",
    )
    # Only a legacy reconciliation target can be identified as such after
    # the column is dropped. Preserve the original attempt timestamps.
    op.execute("ALTER TABLE neatjoy.job_attempts DISABLE TRIGGER trg_job_attempts_updated_at")
    op.execute(
        """
        UPDATE neatjoy.job_attempts AS attempt
        SET purpose = 'reconciliation'
        FROM neatjoy.recovery_actions AS action
        WHERE action.kind = 'reconciliation'
          AND action.target_job_attempt_id = attempt.id
          AND action.job_id = attempt.job_id
        """
    )
    op.execute("ALTER TABLE neatjoy.job_attempts ENABLE TRIGGER trg_job_attempts_updated_at")
    op.create_check_constraint(
        "ck_job_attempts_purpose",
        "job_attempts",
        "purpose IN ('execution', 'reconciliation')",
        schema="neatjoy",
    )
