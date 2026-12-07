"""add user custom tmdb_api_key column

Revision ID: f1b2c3d4e5f6
Revises: e7a1c3f9d2b4
Create Date: 2026-12-08 00:42:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "e7a1c3f9d2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable encrypted custom TMDB API key column to users."""
    op.add_column("users", sa.Column("tmdb_api_key", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove custom TMDB API key column from users."""
    op.drop_column("users", "tmdb_api_key")
