"""add hidden flag on user_show_progress

Revision ID: a2b3c4d5e6f7
Revises: f1b2c3d4e5f6
Create Date: 2026-12-13 11:55:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a2b3c4d5e6f7"
down_revision: str | Sequence[str] | None = "f1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add hidden flag and lookup index to user_show_progress."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {c["name"] for c in inspector.get_columns("user_show_progress")}
    if "hidden" not in existing_cols:
        op.add_column(
            "user_show_progress",
            sa.Column("hidden", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("user_show_progress")}
    if "ix_user_show_progress_user_hidden_last" not in existing_indexes:
        op.create_index(
            "ix_user_show_progress_user_hidden_last",
            "user_show_progress",
            ["user_id", "hidden", "last_watched_at"],
            unique=False,
        )


def downgrade() -> None:
    """Remove hidden index and column from user_show_progress."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("user_show_progress")}
    if "ix_user_show_progress_user_hidden_last" in existing_indexes:
        op.drop_index("ix_user_show_progress_user_hidden_last", table_name="user_show_progress")
    existing_cols = {c["name"] for c in inspector.get_columns("user_show_progress")}
    if "hidden" in existing_cols:
        op.drop_column("user_show_progress", "hidden")
