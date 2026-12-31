"""Add the booking draft, selected property and revision to conversations.

Revision ID: ffaed37c893e
Revises: e4499011e363
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "ffaed37c893e"
down_revision = "e4499011e363"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations", sa.Column("booking_draft", postgresql.JSONB(none_as_null=True), nullable=True),
        schema="neatjoy",
    )
    op.add_column(
        "conversations", sa.Column("selected_customer_property_id", sa.Uuid(), nullable=True),
        schema="neatjoy",
    )
    op.add_column(
        "conversations", sa.Column("booking_revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_conversations_booking_draft", "conversations",
        "booking_draft IS NULL OR jsonb_typeof(booking_draft) = 'object'", schema="neatjoy",
    )
    op.create_check_constraint(
        "ck_conversations_booking_revision", "conversations", "booking_revision >= 0", schema="neatjoy",
    )
    # PostgreSQL skips the composite foreign key when the guest's customer_id is NULL.
    op.create_check_constraint(
        "ck_conversations_property_requires_customer", "conversations",
        "selected_customer_property_id IS NULL OR customer_id IS NOT NULL", schema="neatjoy",
    )
    op.create_unique_constraint(
        "uq_customer_properties_id_customer", "customer_properties", ["id", "customer_id"], schema="neatjoy",
    )
    op.create_foreign_key(
        "fk_conversations_selected_customer_property", "conversations", "customer_properties",
        ["selected_customer_property_id", "customer_id"], ["id", "customer_id"],
        source_schema="neatjoy", referent_schema="neatjoy", ondelete="RESTRICT",
    )
    op.create_index(
        "ix_neatjoy_conversations_selected_customer_property_id", "conversations",
        ["selected_customer_property_id"], schema="neatjoy",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_neatjoy_conversations_selected_customer_property_id", table_name="conversations", schema="neatjoy",
    )
    op.drop_constraint(
        "fk_conversations_selected_customer_property", "conversations", type_="foreignkey", schema="neatjoy",
    )
    op.drop_constraint("uq_customer_properties_id_customer", "customer_properties", type_="unique", schema="neatjoy")
    op.drop_constraint("ck_conversations_property_requires_customer", "conversations", type_="check", schema="neatjoy")
    op.drop_constraint("ck_conversations_booking_revision", "conversations", type_="check", schema="neatjoy")
    op.drop_constraint("ck_conversations_booking_draft", "conversations", type_="check", schema="neatjoy")
    op.drop_column("conversations", "booking_revision", schema="neatjoy")
    op.drop_column("conversations", "selected_customer_property_id", schema="neatjoy")
    op.drop_column("conversations", "booking_draft", schema="neatjoy")
