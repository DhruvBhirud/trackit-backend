import asyncio
import os
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.services.tmdb_client import close_tmdb_clients


def normalize_async_database_url(raw_url: str) -> tuple[str, dict[str, Any]]:
    """Convert Postgres/Neon URLs for asyncpg and extract SSL connect_args."""
    url = raw_url.strip().strip('"').strip("'")
    if not url:
        url = "postgresql+asyncpg://trackit:trackit_dev_password@localhost:5432/trackit"
    if url.startswith("sqlite"):
        return url, {}

    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    ssl_modes = query.pop("sslmode", [])
    query.pop("channel_binding", None)

    connect_args: dict[str, Any] = {}
    ssl_mode = ssl_modes[0].lower() if ssl_modes else ""
    if ssl_mode in ("require", "verify-ca", "verify-full", "prefer") or (
        parsed.hostname and "neon.tech" in parsed.hostname
    ):
        connect_args["ssl"] = "require"

    new_query = urlencode(
        [(k, v) for k, vals in query.items() for v in vals]
    )
    cleaned = urlunparse(parsed._replace(query=new_query))
    return cleaned, connect_args


settings = get_settings()
_db_url, _db_connect_args = normalize_async_database_url(settings.database_url)
_engine_kwargs: dict[str, Any] = {
    "echo": False,
    "pool_pre_ping": True,
    "connect_args": _db_connect_args,
}
if os.environ.get("VERCEL"):
    _engine_kwargs["poolclass"] = NullPool
elif not _db_url.startswith("sqlite"):
    _engine_kwargs.update(
        {
            "pool_size": 10,
            "max_overflow": 20,
            "pool_recycle": 1800,
            "pool_timeout": 30,
        }
    )

engine = create_async_engine(_db_url, **_engine_kwargs)
async_session_factory = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)

_redis_client: Redis | None = None
_schema_ensured = False
_schema_lock = asyncio.Lock()


async def ensure_runtime_schema() -> None:
    """Idempotently ensure newer additive columns exist in Postgres serverless cold starts."""
    global _schema_ensured
    if _schema_ensured or engine.dialect.name != "postgresql":
        _schema_ensured = True
        return
    async with _schema_lock:
        if _schema_ensured:
            return
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE user_show_progress "
                    "ADD COLUMN IF NOT EXISTS hidden BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_user_show_progress_user_hidden_last "
                    "ON user_show_progress (user_id, hidden, last_watched_at)"
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS custom_lists (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        name VARCHAR(120) NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        is_public BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_custom_lists_user_updated "
                    "ON custom_lists (user_id, updated_at)"
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS custom_list_items (
                        id SERIAL PRIMARY KEY,
                        list_id INTEGER NOT NULL REFERENCES custom_lists(id) ON DELETE CASCADE,
                        item_type VARCHAR(16) NOT NULL,
                        movie_id INTEGER NULL REFERENCES movies(id) ON DELETE CASCADE,
                        show_id INTEGER NULL REFERENCES shows(id) ON DELETE CASCADE,
                        position INTEGER NOT NULL DEFAULT 1,
                        notes TEXT NULL,
                        added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_custom_list_items_list_pos "
                    "ON custom_list_items (list_id, position)"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN IF NOT EXISTS notify_new_episodes BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN IF NOT EXISTS notify_movie_releases BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN IF NOT EXISTS watch_region VARCHAR(8) NOT NULL DEFAULT 'US'"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN IF NOT EXISTS streaming_subscriptions "
                    "JSONB NOT NULL DEFAULT '[]'::jsonb"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE notifications "
                    "ADD COLUMN IF NOT EXISTS show_id INTEGER NULL "
                    "REFERENCES shows(id) ON DELETE CASCADE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE notifications "
                    "ADD COLUMN IF NOT EXISTS episode_id INTEGER NULL "
                    "REFERENCES episodes(id) ON DELETE CASCADE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE notifications "
                    "ADD COLUMN IF NOT EXISTS movie_id INTEGER NULL "
                    "REFERENCES movies(id) ON DELETE CASCADE"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE notifications "
                    "ADD COLUMN IF NOT EXISTS release_date DATE NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_user_episode_aired "
                    "ON notifications (user_id, episode_id) "
                    "WHERE type = 'episode_aired' AND episode_id IS NOT NULL"
                )
            )
            await conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_user_movie_released "
                    "ON notifications (user_id, movie_id) "
                    "WHERE type = 'movie_released' AND movie_id IS NOT NULL"
                )
            )
        _schema_ensured = True


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    if not _schema_ensured:
        await ensure_runtime_schema()
    async with async_session_factory() as session:
        yield session


def get_redis() -> Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    return _redis_client


async def close_connections() -> None:
    global _redis_client
    await close_tmdb_clients()
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
    await engine.dispose()
