"""add performance composite indexes

Revision ID: e7a1c3f9d2b4
Revises: d4f8a1b2c3e4
Create Date: 2026-12-07 23:10:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a1c3f9d2b4"
down_revision: str | Sequence[str] | None = "d4f8a1b2c3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES: list[tuple[str, str, list[str]]] = [
    ("ix_users_active_created", "users", ["is_active", "created_at"]),
    (
        "ix_user_follows_following_status_created",
        "user_follows",
        ["following_id", "status", "created_at"],
    ),
    ("ix_user_follows_follower_status", "user_follows", ["follower_id", "status"]),
    ("ix_notifications_user_read", "notifications", ["user_id", "is_read"]),
    ("ix_notifications_user_created", "notifications", ["user_id", "created_at"]),
    ("ix_movies_title", "movies", ["title"]),
    ("ix_movies_last_synced", "movies", ["last_synced_at"]),
    ("ix_shows_name", "shows", ["name"]),
    ("ix_shows_last_synced", "shows", ["last_synced_at"]),
    ("ix_episodes_show_season_air", "episodes", ["show_id", "season_number", "air_date"]),
    (
        "ix_watch_history_user_type_watched",
        "watch_history",
        ["user_id", "item_type", "watched_at"],
    ),
    (
        "ix_watch_history_user_type_movie",
        "watch_history",
        ["user_id", "item_type", "movie_id"],
    ),
    (
        "ix_watch_history_user_type_episode",
        "watch_history",
        ["user_id", "item_type", "episode_id"],
    ),
    (
        "ix_user_show_progress_user_status_last",
        "user_show_progress",
        ["user_id", "status", "last_watched_at"],
    ),
    (
        "ix_watchlist_user_type_movie",
        "watchlist_items",
        ["user_id", "item_type", "movie_id"],
    ),
    (
        "ix_watchlist_user_type_show",
        "watchlist_items",
        ["user_id", "item_type", "show_id"],
    ),
    ("ix_watchlist_user_rank_listed", "watchlist_items", ["user_id", "rank", "listed_at"]),
    ("ix_ratings_user_type_movie", "ratings", ["user_id", "item_type", "movie_id"]),
    ("ix_ratings_user_type_show", "ratings", ["user_id", "item_type", "show_id"]),
    ("ix_ratings_user_rated", "ratings", ["user_id", "rated_at"]),
]


def upgrade() -> None:
    """Create composite and lookup indexes for hot queries."""
    for name, table, columns in _INDEXES:
        op.create_index(name, table, columns, unique=False)


def downgrade() -> None:
    """Drop composite and lookup indexes."""
    for name, table, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
