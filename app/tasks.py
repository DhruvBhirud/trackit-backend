import asyncio
from datetime import timedelta

from celery import Celery
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Movie, Show, utcnow
from app.services.catalog_service import get_or_import_movie, get_or_import_show
from app.services.notification_service import sync_all_users_release_notifications

settings = get_settings()

celery_app = Celery(
    "trackit",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.beat_schedule = {
    "resync-stale-catalog-daily": {
        "task": "app.tasks.resync_stale_catalog",
        "schedule": 60 * 60 * 24,
    },
    "sync-release-notifications-daily": {
        "task": "app.tasks.sync_daily_release_notifications",
        "schedule": 60 * 60 * 24,
    },
}


async def _resync_stale_items() -> dict[str, int]:
    cutoff = utcnow() - timedelta(days=7)
    movies_synced = 0
    shows_synced = 0
    async with async_session_factory() as db:
        movie_ids = list(
            (
                await db.execute(
                    select(Movie.tmdb_id).where(Movie.last_synced_at < cutoff).limit(50)
                )
            )
            .scalars()
            .all()
        )
        for tmdb_id in movie_ids:
            await get_or_import_movie(db, tmdb_id, force_refresh=True)
            movies_synced += 1

        show_ids = list(
            (
                await db.execute(
                    select(Show.tmdb_id).where(Show.last_synced_at < cutoff).limit(25)
                )
            )
            .scalars()
            .all()
        )
        for tmdb_id in show_ids:
            await get_or_import_show(db, tmdb_id, force_refresh=True)
            shows_synced += 1
    return {"movies_synced": movies_synced, "shows_synced": shows_synced}


@celery_app.task(name="app.tasks.resync_stale_catalog")
def resync_stale_catalog() -> dict[str, int]:
    return asyncio.run(_resync_stale_items())


async def _run_release_notifications() -> dict[str, int]:
    async with async_session_factory() as db:
        return await sync_all_users_release_notifications(db)


@celery_app.task(name="app.tasks.sync_daily_release_notifications")
def sync_daily_release_notifications() -> dict[str, int]:
    return asyncio.run(_run_release_notifications())
