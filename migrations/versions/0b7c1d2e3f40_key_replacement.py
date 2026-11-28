"""Keys can be marked for replacement by an administrator.

Revision ID: 0b7c1d2e3f40
Revises: d9c5ce1a9108
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0b7c1d2e3f40"
down_revision: str | None = "d9c5ce1a9108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "api_keys", sa.Column("replacement_requested_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("api_keys", "replacement_requested_at")
