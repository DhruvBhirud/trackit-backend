"""add custom_lists and custom_list_items tables

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-12-13 22:05:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3c4d5e6f7a8"
down_revision: str | Sequence[str] | None = "a2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "custom_lists" not in tables:
        op.create_table(
            "custom_lists",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("is_public", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_custom_lists_user_id", "custom_lists", ["user_id"])
        op.create_index(
            "ix_custom_lists_user_updated", "custom_lists", ["user_id", "updated_at"]
        )

    if "custom_list_items" not in tables:
        op.create_table(
            "custom_list_items",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "list_id",
                sa.Integer(),
                sa.ForeignKey("custom_lists.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("item_type", sa.String(length=16), nullable=False),
            sa.Column("movie_id", sa.Integer(), sa.ForeignKey("movies.id", ondelete="CASCADE"), nullable=True),
            sa.Column("show_id", sa.Integer(), sa.ForeignKey("shows.id", ondelete="CASCADE"), nullable=True),
            sa.Column("position", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_custom_list_items_list_id", "custom_list_items", ["list_id"])
        op.create_index("ix_custom_list_items_item_type", "custom_list_items", ["item_type"])
        op.create_index(
            "ix_custom_list_items_list_pos", "custom_list_items", ["list_id", "position"]
        )
        op.create_index(
            "ix_custom_list_items_type_movie",
            "custom_list_items",
            ["list_id", "item_type", "movie_id"],
        )
        op.create_index(
            "ix_custom_list_items_type_show",
            "custom_list_items",
            ["list_id", "item_type", "show_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "custom_list_items" in tables:
        op.drop_table("custom_list_items")
    if "custom_lists" in tables:
        op.drop_table("custom_lists")
