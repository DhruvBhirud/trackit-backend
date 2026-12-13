import time
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_redis
from app.models import (
    Episode,
    Movie,
    Notification,
    User,
    UserShowProgress,
    WatchHistory,
    WatchlistItem,
)

# Best-effort per-process fallback when Redis is unavailable (for unread-count polling).
_local_sync_timestamps: dict[int, float] = {}


async def _acquire_sync_lease(user_id: int, ttl_seconds: int = 900) -> bool:
    key = f"trackit:release_sync:{user_id}"
    try:
        acquired = await get_redis().set(key, "1", nx=True, ex=ttl_seconds)
        return bool(acquired)
    except Exception:
        now = time.monotonic()
        last = _local_sync_timestamps.get(user_id)
        if last is not None and (now - last) < ttl_seconds:
            return False
        _local_sync_timestamps[user_id] = now
        if len(_local_sync_timestamps) > 2048:
            cutoff = now - ttl_seconds
            stale = [k for k, ts in _local_sync_timestamps.items() if ts < cutoff]
            for k in stale:
                _local_sync_timestamps.pop(k, None)
        return True


async def sync_release_notifications_for_user(
    db: AsyncSession,
    user: User,
    *,
    today: date | None = None,
    lookback_days: int = 2,
) -> int:
    """Create unread notifications for recently aired tracked episodes & released watchlist movies.

    Respects ``user.notify_new_episodes`` and ``user.notify_movie_releases`` settings and
    deduplicates against both existing notifications and items the user already watched.
    """
    want_episodes = bool(getattr(user, "notify_new_episodes", True))
    want_movies = bool(getattr(user, "notify_movie_releases", True))
    if not want_episodes and not want_movies:
        return 0

    ref_today = today or datetime.now(UTC).date()
    window_start = ref_today - timedelta(days=lookback_days)
    to_insert: list[Notification] = []

    if want_episodes:
        prog_rows = (
            await db.execute(
                select(UserShowProgress.show_id, UserShowProgress.hidden).where(
                    UserShowProgress.user_id == user.id
                )
            )
        ).all()
        hidden_show_ids = {row.show_id for row in prog_rows if row.hidden}
        tracked_show_ids = {row.show_id for row in prog_rows if not row.hidden}

        wl_show_ids = set(
            (
                await db.execute(
                    select(WatchlistItem.show_id).where(
                        WatchlistItem.user_id == user.id,
                        WatchlistItem.item_type == "show",
                        WatchlistItem.show_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        candidate_show_ids = [
            sid for sid in (tracked_show_ids | wl_show_ids) if sid and sid not in hidden_show_ids
        ]

        if candidate_show_ids:
            recent_eps = list(
                (
                    await db.execute(
                        select(Episode).where(
                            Episode.show_id.in_(candidate_show_ids),
                            Episode.season_number > 0,
                            Episode.air_date.is_not(None),
                            Episode.air_date >= window_start,
                            Episode.air_date <= ref_today,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if recent_eps:
                ep_ids = [ep.id for ep in recent_eps]
                watched_ep_ids = set(
                    (
                        await db.execute(
                            select(WatchHistory.episode_id).where(
                                WatchHistory.user_id == user.id,
                                WatchHistory.item_type == "episode",
                                WatchHistory.episode_id.in_(ep_ids),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                already_notified_ep_ids = set(
                    (
                        await db.execute(
                            select(Notification.episode_id).where(
                                Notification.user_id == user.id,
                                Notification.type == "episode_aired",
                                Notification.episode_id.in_(ep_ids),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for ep in recent_eps:
                    if ep.id in watched_ep_ids or ep.id in already_notified_ep_ids:
                        continue
                    to_insert.append(
                        Notification(
                            user_id=user.id,
                            actor_id=None,
                            type="episode_aired",
                            show_id=ep.show_id,
                            episode_id=ep.id,
                            release_date=ep.air_date,
                            is_read=False,
                        )
                    )

    if want_movies:
        wl_movie_ids = list(
            (
                await db.execute(
                    select(WatchlistItem.movie_id).where(
                        WatchlistItem.user_id == user.id,
                        WatchlistItem.item_type == "movie",
                        WatchlistItem.movie_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if wl_movie_ids:
            released_movies = list(
                (
                    await db.execute(
                        select(Movie).where(
                            Movie.id.in_(wl_movie_ids),
                            Movie.release_date.is_not(None),
                            Movie.release_date >= window_start,
                            Movie.release_date <= ref_today,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if released_movies:
                movie_ids = [m.id for m in released_movies]
                watched_movie_ids = set(
                    (
                        await db.execute(
                            select(WatchHistory.movie_id).where(
                                WatchHistory.user_id == user.id,
                                WatchHistory.item_type == "movie",
                                WatchHistory.movie_id.in_(movie_ids),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                already_notified_movie_ids = set(
                    (
                        await db.execute(
                            select(Notification.movie_id).where(
                                Notification.user_id == user.id,
                                Notification.type == "movie_released",
                                Notification.movie_id.in_(movie_ids),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for movie in released_movies:
                    if (
                        movie.id in watched_movie_ids
                        or movie.id in already_notified_movie_ids
                    ):
                        continue
                    to_insert.append(
                        Notification(
                            user_id=user.id,
                            actor_id=None,
                            type="movie_released",
                            movie_id=movie.id,
                            release_date=movie.release_date,
                            is_read=False,
                        )
                    )

    if not to_insert:
        return 0

    db.add_all(to_insert)
    try:
        await db.commit()
        return len(to_insert)
    except IntegrityError:
        # Handle rare race conditions with concurrent notification generation safely.
        await db.rollback()
        created = 0
        for row in to_insert:
            db.add(row)
            try:
                await db.commit()
                created += 1
            except IntegrityError:
                await db.rollback()
        return created


async def maybe_sync_user_release_notifications(
    db: AsyncSession,
    user: User,
    *,
    min_interval_seconds: int = 900,
) -> int:
    if not getattr(user, "notify_new_episodes", True) and not getattr(
        user, "notify_movie_releases", True
    ):
        return 0
    if not await _acquire_sync_lease(user.id, ttl_seconds=min_interval_seconds):
        return 0
    return await sync_release_notifications_for_user(db, user)


async def sync_all_users_release_notifications(db: AsyncSession) -> dict[str, int]:
    users = list(
        (
            await db.execute(
                select(User).where(
                    User.is_active.is_(True),
                    (User.notify_new_episodes.is_(True)) | (User.notify_movie_releases.is_(True)),
                )
            )
        )
        .scalars()
        .all()
    )
    users_checked = 0
    notifications_created = 0
    for user in users:
        users_checked += 1
        notifications_created += await sync_release_notifications_for_user(db, user)
    return {
        "users_checked": users_checked,
        "notifications_created": notifications_created,
    }
