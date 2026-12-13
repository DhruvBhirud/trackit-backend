"""add watch_region and streaming_subscriptions to users

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-12-14 00:35:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5e6f7a8b9c0"
down_revision: str | Sequence[str] | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {c["name"] for c in inspector.get_columns("users")}

    if "watch_region" not in user_cols:
        op.add_column(
            "users",
            sa.Column(
                "watch_region",
                sa.String(length=8),
                nullable=False,
                server_default="US",
            ),
        )
    if "streaming_subscriptions" not in user_cols:
        op.add_column(
            "users",
            sa.Column(
                "streaming_subscriptions",
                sa.JSON(),
                nullable=False,
                server_default="[]",
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {c["name"] for c in inspector.get_columns("users")}
    for col in ("streaming_subscriptions", "watch_region"):
        if col in user_cols:
            op.drop_column("users", col)
