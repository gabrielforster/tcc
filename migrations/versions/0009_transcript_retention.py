"""Record when a conversation's transcript was erased.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_conversations_tenant_closed_at", "conversations", ["tenant_id", "closed_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_conversations_tenant_closed_at", table_name="conversations")
    op.drop_column("conversations", "purged_at")
