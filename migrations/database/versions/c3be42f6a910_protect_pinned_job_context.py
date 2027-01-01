"""Protect published context versions and each Job's original selection.

Revision ID: c3be42f6a910
Revises: 636df00f59ee
"""

from alembic import op

revision = "c3be42f6a910"
down_revision = "636df00f59ee"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "REVOKE UPDATE ON neatjoy.context_items, neatjoy.job_contexts, "
        "neatjoy.job_context_items FROM neatjoy_app"
    )
    op.execute("GRANT UPDATE (is_active) ON neatjoy.context_items TO neatjoy_app")
    # The first claim inserts all links before its Attempt. Even an absent
    # optional key must remain absent once the Job has started.
    op.execute("""
        CREATE POLICY job_context_items_before_first_attempt
        ON neatjoy.job_context_items AS RESTRICTIVE FOR INSERT TO neatjoy_app
        WITH CHECK (NOT EXISTS (
            SELECT 1 FROM neatjoy.job_contexts AS context
            JOIN neatjoy.job_attempts AS attempt ON attempt.job_id = context.job_id
            WHERE context.id = job_context_items.job_context_id
        ))
    """)


def downgrade() -> None:
    op.execute("DROP POLICY job_context_items_before_first_attempt ON neatjoy.job_context_items")
    op.execute("REVOKE UPDATE (is_active) ON neatjoy.context_items FROM neatjoy_app")
    op.execute(
        "GRANT UPDATE ON neatjoy.context_items, neatjoy.job_contexts, "
        "neatjoy.job_context_items TO neatjoy_app"
    )
