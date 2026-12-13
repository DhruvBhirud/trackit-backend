from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import case, delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    Episode,
    Movie,
    PlaybackProgress,
    Rating,
    Season,
    Show,
    UserActivity,
    UserShowProgress,
    WatchHistory,
    WatchlistItem,
    utcnow,
)
from app.services.auth_service import ensure_utc


def resolve_watched_at(
    raw_value: datetime | str | None, fallback_date: date | None = None
) -> datetime:
    if raw_value is None:
        return utcnow()
    if isinstance(raw_value, datetime):
        return ensure_utc(raw_value) or utcnow()
    if isinstance(raw_value, str):
        if raw_value.lower() == "released":
            if fallback_date is not None:
                return datetime.combine(fallback_date, time.min, tzinfo=UTC)
            return utcnow()
        parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
        return ensure_utc(parsed) or utcnow()
    return utcnow()


async def touch_activity(db: AsyncSession, user_id: int, *fields: str) -> UserActivity:
    res = await db.execute(select(UserActivity).where(UserActivity.user_id == user_id))
    activity = res.scalar_one_or_none()
    now = utcnow()
    if activity is None:
        activity = UserActivity(user_id=user_id, all_updated_at=now)
        db.add(activity)
    for field in fields:
        if hasattr(activity, field):
            setattr(activity, field, now)
    activity.all_updated_at = now
    await db.flush()
    return activity


class HistoryService:
    def __init__(self, db: AsyncSession, user_id: int) -> None:
        self.db = db
        self.user_id = user_id

    async def add_movie(
        self,
        movie: Movie,
        watched_at: datetime | str | None = None,
        action: str = "watch",
    ) -> WatchHistory:
        dt = resolve_watched_at(watched_at, movie.release_date)
        entry = WatchHistory(
            user_id=self.user_id,
            item_type="movie",
            movie_id=movie.id,
            watched_at=dt,
            action=action,
        )
        self.db.add(entry)
        await self.db.execute(
            delete(WatchlistItem).where(
                WatchlistItem.user_id == self.user_id,
                WatchlistItem.item_type == "movie",
                WatchlistItem.movie_id == movie.id,
            )
        )
        await touch_activity(self.db, self.user_id, "movies_watched_at")
        await self.db.flush()
        return entry

    async def add_episode(
        self,
        episode: Episode,
        watched_at: datetime | str | None = None,
        action: str = "watch",
        *,
        recompute: bool = True,
    ) -> WatchHistory:
        entries = await self.add_episodes_bulk(
            [(episode, watched_at)],
            action=action,
            recompute_show_ids={episode.show_id} if recompute else None,
        )
        return entries[0]

    async def add_episodes_bulk(
        self,
        episodes_with_dates: list[tuple[Episode, datetime | str | None]],
        action: str = "watch",
        *,
        recompute_show_ids: set[int] | None = None,
    ) -> list[WatchHistory]:
        if not episodes_with_dates:
            return []

        entries = [
            WatchHistory(
                user_id=self.user_id,
                item_type="episode",
                episode_id=ep.id,
                watched_at=resolve_watched_at(watched_at, ep.air_date),
                action=action,
            )
            for ep, watched_at in episodes_with_dates
        ]
        self.db.add_all(entries)

        ep_ids = [ep.id for ep, _ in episodes_with_dates]
        for start in range(0, len(ep_ids), 500):
            chunk = ep_ids[start : start + 500]
            await self.db.execute(
                delete(WatchlistItem).where(
                    WatchlistItem.user_id == self.user_id,
                    WatchlistItem.item_type == "episode",
                    WatchlistItem.episode_id.in_(chunk),
                )
            )

        await touch_activity(self.db, self.user_id, "episodes_watched_at")
        await self.db.flush()

        for show_id in recompute_show_ids or ():
            await self.recompute_show_progress(show_id)

        return entries

    async def add_show_selection(
        self,
        show: Show,
        seasons_spec: list[Any] | None = None,
        default_watched_at: datetime | str | None = None,
    ) -> int:
        res = await self.db.execute(
            select(Episode)
            .where(Episode.show_id == show.id)
            .order_by(Episode.season_number, Episode.episode_number)
        )
        all_eps = list(res.scalars().all())
        ep_by_key = {(e.season_number, e.episode_number): e for e in all_eps}
        eps_by_season: dict[int, list[Episode]] = {}
        for ep in all_eps:
            eps_by_season.setdefault(ep.season_number, []).append(ep)

        batch: list[tuple[Episode, datetime | str | None]] = []
        today = date.today()
        if not seasons_spec:
            for ep in all_eps:
                if ep.season_number == 0:
                    continue
                if ep.air_date is not None and ep.air_date > today:
                    continue
                batch.append((ep, default_watched_at))
        else:
            for s_item in seasons_spec:
                s_num = s_item.number if hasattr(s_item, "number") else s_item["number"]
                s_watched = (
                    s_item.watched_at
                    if hasattr(s_item, "watched_at")
                    else s_item.get("watched_at")
                ) or default_watched_at
                ep_items = (
                    s_item.episodes if hasattr(s_item, "episodes") else s_item.get("episodes")
                )
                if not ep_items:
                    for ep in eps_by_season.get(int(s_num), []):
                        batch.append((ep, s_watched))
                else:
                    for e_item in ep_items:
                        e_num = (
                            e_item.number if hasattr(e_item, "number") else e_item["number"]
                        )
                        e_watched = (
                            e_item.watched_at
                            if hasattr(e_item, "watched_at")
                            else e_item.get("watched_at")
                        ) or s_watched
                        ep = ep_by_key.get((int(s_num), int(e_num)))
                        if ep is not None:
                            batch.append((ep, e_watched))

        if batch:
            await self.add_episodes_bulk(batch)
            await self.db.execute(
                delete(WatchlistItem).where(
                    WatchlistItem.user_id == self.user_id,
                    WatchlistItem.item_type == "show",
                    WatchlistItem.show_id == show.id,
                )
            )
            await self.recompute_show_progress(show.id)
        return len(batch)

    async def remove_history_by_ids(self, history_ids: list[int]) -> tuple[int, int]:
        if not history_ids:
            return 0, 0
        res = await self.db.execute(
            select(WatchHistory)
            .options(selectinload(WatchHistory.episode))
            .where(WatchHistory.user_id == self.user_id, WatchHistory.id.in_(history_ids))
        )
        rows = list(res.scalars().all())
        movies_deleted = 0
        episodes_deleted = 0
        affected_shows: set[int] = set()
        for row in rows:
            if row.item_type == "movie":
                movies_deleted += 1
            elif row.item_type == "episode":
                episodes_deleted += 1
                if row.episode is not None:
                    affected_shows.add(row.episode.show_id)
            await self.db.delete(row)
        await self.db.flush()
        for show_id in affected_shows:
            await self.recompute_show_progress(show_id)
        if movies_deleted:
            await touch_activity(self.db, self.user_id, "movies_watched_at")
        if episodes_deleted:
            await touch_activity(self.db, self.user_id, "episodes_watched_at")
        return movies_deleted, episodes_deleted

    async def remove_history_for_movie(self, movie_id: int) -> int:
        res = await self.db.execute(
            delete(WatchHistory).where(
                WatchHistory.user_id == self.user_id,
                WatchHistory.item_type == "movie",
                WatchHistory.movie_id == movie_id,
            )
        )
        count = res.rowcount or 0
        if count:
            await touch_activity(self.db, self.user_id, "movies_watched_at")
        return count

    async def remove_history_for_episodes(self, episode_ids: list[int], show_id: int | None) -> int:
        if not episode_ids:
            return 0
        count = 0
        for start in range(0, len(episode_ids), 500):
            chunk = episode_ids[start : start + 500]
            res = await self.db.execute(
                delete(WatchHistory).where(
                    WatchHistory.user_id == self.user_id,
                    WatchHistory.item_type == "episode",
                    WatchHistory.episode_id.in_(chunk),
                )
            )
            count += res.rowcount or 0
        if count:
            await touch_activity(self.db, self.user_id, "episodes_watched_at")
            if show_id is not None:
                await self.recompute_show_progress(show_id)
        return count

    async def recompute_show_progress(self, show_id: int) -> UserShowProgress:
        today = date.today()
        ep_rows = (
            await self.db.execute(
                select(Episode.id, Episode.air_date).where(
                    Episode.show_id == show_id, Episode.season_number > 0
                )
            )
        ).all()
        aired_ids = {
            row.id for row in ep_rows if row.air_date is not None and row.air_date <= today
        }
        aired_count = len(aired_ids)

        hist_stmt = (
            select(
                WatchHistory.episode_id,
                func.max(WatchHistory.watched_at).label("last_watched"),
            )
            .join(Episode, WatchHistory.episode_id == Episode.id)
            .where(
                WatchHistory.user_id == self.user_id,
                WatchHistory.item_type == "episode",
                Episode.show_id == show_id,
                Episode.season_number > 0,
            )
            .group_by(WatchHistory.episode_id)
        )
        hist_res = await self.db.execute(hist_stmt)
        watched_rows = hist_res.all()

        distinct_aired_watched = {
            row.episode_id for row in watched_rows if row.episode_id in aired_ids
        }
        completed_count = len(distinct_aired_watched)
        last_watched_at = max(
            (ensure_utc(row.last_watched) for row in watched_rows if row.last_watched),
            default=None,
        )

        progress_percent = (
            round(min(100.0, (completed_count / aired_count) * 100.0), 2)
            if aired_count > 0
            else 0.0
        )
        if aired_count > 0 and completed_count >= aired_count:
            status = "completed"
        elif completed_count > 0 or len(watched_rows) > 0:
            status = "watching"
        else:
            status = "plan_to_watch"

        prog_res = await self.db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == self.user_id,
                UserShowProgress.show_id == show_id,
            )
        )
        progress = prog_res.scalar_one_or_none()
        if progress is None:
            progress = UserShowProgress(user_id=self.user_id, show_id=show_id)
            self.db.add(progress)

        progress.episodes_watched = completed_count
        progress.aired_episodes = aired_count
        progress.progress_percent = progress_percent
        progress.status = status
        progress.last_watched_at = last_watched_at
        await self.db.flush()
        return progress

    async def get_show_progress_detail(
        self, show: Show, *, include_specials: bool = False
    ) -> dict[str, Any]:
        today = date.today()
        season_res = await self.db.execute(
            select(Season)
            .options(selectinload(Season.episodes))
            .where(Season.show_id == show.id)
            .order_by(Season.tmdb_season_number)
        )
        seasons = list(season_res.scalars().all())

        hist_res = await self.db.execute(
            select(
                WatchHistory.episode_id,
                func.max(WatchHistory.watched_at).label("last_watched_at"),
                func.count(WatchHistory.id).label("plays"),
            )
            .join(Episode, WatchHistory.episode_id == Episode.id)
            .where(
                WatchHistory.user_id == self.user_id,
                WatchHistory.item_type == "episode",
                Episode.show_id == show.id,
            )
            .group_by(WatchHistory.episode_id)
        )
        hist_rows = hist_res.all()
        watched_map: dict[int, datetime] = {
            row.episode_id: ensure_utc(row.last_watched_at)
            for row in hist_rows
            if row.episode_id is not None and row.last_watched_at is not None
        }
        plays_map: dict[int, int] = {
            int(row.episode_id): int(row.plays)
            for row in hist_rows
            if row.episode_id is not None
        }

        prog_res = await self.db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == self.user_id,
                UserShowProgress.show_id == show.id,
            )
        )
        prog_row = prog_res.scalar_one_or_none()

        total_aired = 0
        total_completed = 0
        overall_last_watched: datetime | None = None
        seasons_out: list[dict[str, Any]] = []
        next_episode: Episode | None = None
        last_episode: Episode | None = None

        for season in seasons:
            if not include_specials and season.tmdb_season_number == 0:
                continue
            s_aired = 0
            s_completed = 0
            eps_out: list[dict[str, Any]] = []
            for ep in sorted(season.episodes, key=lambda e: e.episode_number):
                is_aired = ep.air_date is not None and ep.air_date <= today
                if not is_aired:
                    continue
                s_aired += 1
                watched_dt = watched_map.get(ep.id)
                is_completed = watched_dt is not None
                if is_completed:
                    s_completed += 1
                    last_episode = ep
                    if overall_last_watched is None or (
                        watched_dt is not None and watched_dt > overall_last_watched
                    ):
                        overall_last_watched = watched_dt
                elif next_episode is None and season.tmdb_season_number > 0:
                    next_episode = ep

                eps_out.append(
                    {
                        "number": ep.episode_number,
                        "completed": is_completed,
                        "last_watched_at": watched_dt,
                    }
                )

            total_aired += s_aired
            total_completed += s_completed
            seasons_out.append(
                {
                    "number": season.tmdb_season_number,
                    "title": season.name or f"Season {season.tmdb_season_number}",
                    "aired": s_aired,
                    "completed": s_completed,
                    "episodes": eps_out,
                }
            )

        return {
            "aired": total_aired,
            "completed": total_completed,
            "last_watched_at": overall_last_watched,
            "hidden": bool(prog_row.hidden) if prog_row else False,
            "reset_at": ensure_utc(prog_row.reset_at) if prog_row else None,
            "seasons": seasons_out,
            "hidden_seasons": [],
            "next_episode": next_episode,
            "last_episode": last_episode,
            "watched_episode_ids": list(watched_map.keys()),
            "episode_plays": plays_map,
        }


async def get_next_episodes_for_shows(
    db: AsyncSession, user_id: int, show_ids: list[int]
) -> dict[int, Episode | None]:
    """Fetch the next unwatched aired episode for a page of shows in 1 SQL query."""
    if not show_ids:
        return {}
    today = date.today()
    watched_exists = exists(
        select(WatchHistory.id).where(
            WatchHistory.user_id == user_id,
            WatchHistory.item_type == "episode",
            WatchHistory.episode_id == Episode.id,
        )
    )
    ranked = (
        select(
            Episode.id.label("ep_id"),
            func.row_number()
            .over(
                partition_by=Episode.show_id,
                order_by=(Episode.season_number.asc(), Episode.episode_number.asc()),
            )
            .label("rn"),
        )
        .where(
            Episode.show_id.in_(show_ids),
            Episode.season_number > 0,
            Episode.air_date.is_not(None),
            Episode.air_date <= today,
            ~watched_exists,
        )
        .subquery()
    )
    next_eps = (
        await db.execute(
            select(Episode)
            .join(ranked, Episode.id == ranked.c.ep_id)
            .where(ranked.c.rn == 1)
        )
    ).scalars().all()
    next_by_show: dict[int, Episode | None] = {sid: None for sid in show_ids}
    for ep in next_eps:
        next_by_show[ep.show_id] = ep
    return next_by_show


async def compute_user_stats(db: AsyncSession, user_id: int) -> dict[str, int]:
    hist_row = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(case((WatchHistory.item_type == "movie", 1), else_=0)), 0
                ).label("movies_watched"),
                func.coalesce(
                    func.sum(case((WatchHistory.item_type == "episode", 1), else_=0)), 0
                ).label("episodes_watched"),
                func.coalesce(
                    func.sum(
                        case(
                            (WatchHistory.item_type == "movie", func.coalesce(Movie.runtime, 110)),
                            else_=0,
                        )
                    ),
                    0,
                ).label("movie_minutes"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                WatchHistory.item_type == "episode",
                                func.coalesce(Episode.runtime, 42),
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("ep_minutes"),
            )
            .select_from(WatchHistory)
            .outerjoin(Movie, WatchHistory.movie_id == Movie.id)
            .outerjoin(Episode, WatchHistory.episode_id == Episode.id)
            .where(WatchHistory.user_id == user_id)
        )
    ).one()

    prog_row = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(case((UserShowProgress.status == "watching", 1), else_=0)), 0
                ).label("shows_watching"),
                func.coalesce(
                    func.sum(case((UserShowProgress.status == "completed", 1), else_=0)), 0
                ).label("shows_completed"),
            ).where(UserShowProgress.user_id == user_id)
        )
    ).one()

    ratings_subq = (
        select(func.count(Rating.id))
        .where(Rating.user_id == user_id)
        .scalar_subquery()
    )
    watchlist_subq = (
        select(func.count(WatchlistItem.id))
        .where(WatchlistItem.user_id == user_id)
        .scalar_subquery()
    )
    meta_row = (
        await db.execute(
            select(
                ratings_subq.label("ratings_count"),
                watchlist_subq.label("watchlist_count"),
            )
        )
    ).one()

    return {
        "movies_watched": int(hist_row.movies_watched or 0),
        "episodes_watched": int(hist_row.episodes_watched or 0),
        "shows_watching": int(prog_row.shows_watching or 0),
        "shows_completed": int(prog_row.shows_completed or 0),
        "total_watch_minutes": int(hist_row.movie_minutes or 0) + int(hist_row.ep_minutes or 0),
        "ratings_count": int(meta_row.ratings_count or 0),
        "watchlist_count": int(meta_row.watchlist_count or 0),
    }


async def upsert_playback_progress(
    db: AsyncSession,
    *,
    user_id: int,
    item_type: str,
    progress: float,
    movie_id: int | None = None,
    episode_id: int | None = None,
) -> PlaybackProgress:
    stmt = select(PlaybackProgress).where(
        PlaybackProgress.user_id == user_id,
        PlaybackProgress.item_type == item_type,
    )
    if item_type == "movie":
        stmt = stmt.where(PlaybackProgress.movie_id == movie_id)
    else:
        stmt = stmt.where(PlaybackProgress.episode_id == episode_id)

    res = await db.execute(stmt)
    row = res.scalar_one_or_none()
    if row is None:
        row = PlaybackProgress(
            user_id=user_id,
            item_type=item_type,
            movie_id=movie_id,
            episode_id=episode_id,
        )
        db.add(row)
    row.progress = max(0.0, min(100.0, float(progress)))
    row.paused_at = utcnow()
    field = "movies_paused_at" if item_type == "movie" else "episodes_paused_at"
    await touch_activity(db, user_id, field)
    await db.flush()
    return row
