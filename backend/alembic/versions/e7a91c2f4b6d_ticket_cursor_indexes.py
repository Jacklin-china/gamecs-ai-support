"""Add indexes for stable ticket keyset pagination.

Revision ID: e7a91c2f4b6d
Revises: d4a12ef75b20
"""
from alembic import op

revision = "e7a91c2f4b6d"
down_revision = "d4a12ef75b20"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_tickets_created_id", "tickets", ["created_at", "id"])
    op.create_index("ix_tickets_status_created_id", "tickets", ["status", "created_at", "id"])


def downgrade():
    op.drop_index("ix_tickets_status_created_id", table_name="tickets")
    op.drop_index("ix_tickets_created_id", table_name="tickets")
