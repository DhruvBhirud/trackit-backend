"""add release notification fields and user opt-out preferences

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-13 22:20:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d5e6f7a8b9"
down_revision: str | Sequence[str] | None = "b3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    user_cols = {c["name"] for c in inspector.get_columns("users")}
    if "notify_new_episodes" not in user_cols:
        op.add_column(
            "users",
            sa.Column(
                "notify_new_episodes",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
        )
    if "notify_movie_releases" not in user_cols:
        op.add_column(
            "users",
            sa.Column(
                "notify_movie_releases",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
        )

    notif_cols = {c["name"] for c in inspector.get_columns("notifications")}
    if "show_id" not in notif_cols:
        op.add_column(
            "notifications",
            sa.Column(
                "show_id",
                sa.Integer(),
                sa.ForeignKey("shows.id", ondelete="CASCADE"),
                nullable=True,
            ),
        )
    if "episode_id" not in notif_cols:
        op.add_column(
            "notifications",
            sa.Column(
                "episode_id",
                sa.Integer(),
                sa.ForeignKey("episodes.id", ondelete="CASCADE"),
                nullable=True,
            ),
        )
    if "movie_id" not in notif_cols:
        op.add_column(
            "notifications",
            sa.Column(
                "movie_id",
                sa.Integer(),
                sa.ForeignKey("movies.id", ondelete="CASCADE"),
                nullable=True,
            ),
        )
    if "release_date" not in notif_cols:
        op.add_column(
            "notifications",
            sa.Column("release_date", sa.Date(), nullable=True),
        )

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("notifications")}
    if "uq_notifications_user_episode_aired" not in existing_indexes:
        op.create_index(
            "uq_notifications_user_episode_aired",
            "notifications",
            ["user_id", "episode_id"],
            unique=True,
            sqlite_where=sa.text("type = 'episode_aired' AND episode_id IS NOT NULL"),
            postgresql_where=sa.text("type = 'episode_aired' AND episode_id IS NOT NULL"),
        )
    if "uq_notifications_user_movie_released" not in existing_indexes:
        op.create_index(
            "uq_notifications_user_movie_released",
            "notifications",
            ["user_id", "movie_id"],
            unique=True,
            sqlite_where=sa.text("type = 'movie_released' AND movie_id IS NOT NULL"),
            postgresql_where=sa.text("type = 'movie_released' AND movie_id IS NOT NULL"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("notifications")}
    if "uq_notifications_user_movie_released" in existing_indexes:
        op.drop_index("uq_notifications_user_movie_released", table_name="notifications")
    if "uq_notifications_user_episode_aired" in existing_indexes:
        op.drop_index("uq_notifications_user_episode_aired", table_name="notifications")

    notif_cols = {c["name"] for c in inspector.get_columns("notifications")}
    for col in ("release_date", "movie_id", "episode_id", "show_id"):
        if col in notif_cols:
            op.drop_column("notifications", col)

    user_cols = {c["name"] for c in inspector.get_columns("users")}
    for col in ("notify_movie_releases", "notify_new_episodes"):
        if col in user_cols:
            op.drop_column("users", col)
