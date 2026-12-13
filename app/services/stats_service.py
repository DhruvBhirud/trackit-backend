from calendar import month_abbr
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Episode, Movie, Show, WatchHistory
from app.schemas import (
    MonthlyWatchStatOut,
    NamedStatBucketOut,
    UserStatsOut,
    YearInReviewTopItemOut,
    YearlyStatsOut,
)
from app.services.auth_service import ensure_utc
from app.services.catalog_search import _DEFAULT_MOVIE_GENRES, _DEFAULT_TV_GENRES
from app.services.tracking_service import compute_user_stats

_GENRE_ID_NAME_MAP: dict[int, str] = {
    **dict(_DEFAULT_TV_GENRES),
    **dict(_DEFAULT_MOVIE_GENRES),
}


def _extract_genres(raw_data: Any) -> list[str]:
    if not isinstance(raw_data, dict):
        return []
    seen: set[str] = set()
    names: list[str] = []

    genres = raw_data.get("genres")
    if isinstance(genres, list):
        for g in genres:
            if isinstance(g, dict):
                name = str(g.get("name") or "").strip()
            elif isinstance(g, str):
                name = g.strip()
            else:
                name = ""
            if name and name not in seen:
                seen.add(name)
                names.append(name)

    if not names:
        genre_ids = raw_data.get("genre_ids")
        if isinstance(genre_ids, list):
            for gid in genre_ids:
                try:
                    mapped = _GENRE_ID_NAME_MAP.get(int(gid))
                except (TypeError, ValueError):
                    mapped = None
                if mapped and mapped not in seen:
                    seen.add(mapped)
                    names.append(mapped)

    return names


def _decade_label(year: int | None) -> str | None:
    if year is None or year < 1880 or year > 2100:
        return None
    return f"{(year // 10) * 10}s"


def _longest_streak(dates: set[date]) -> int:
    if not dates:
        return 0
    ordered = sorted(dates)
    best = 1
    current = 1
    for idx in range(1, len(ordered)):
        if ordered[idx] - ordered[idx - 1] == timedelta(days=1):
            current += 1
            if current > best:
                best = current
        else:
            current = 1
    return best


def _last_12_month_keys(ref: date) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    year = ref.year
    month = ref.month
    for _ in range(12):
        out.append((year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    out.reverse()
    return out


async def _fetch_history_rows(db: AsyncSession, user_id: int) -> list[Any]:
    stmt = (
        select(
            WatchHistory.item_type,
            WatchHistory.watched_at,
            Movie.id.label("movie_id"),
            Movie.title.label("movie_title"),
            Movie.poster_path.label("movie_poster"),
            Movie.year.label("movie_year"),
            Movie.runtime.label("movie_runtime"),
            Movie.raw_data.label("movie_raw"),
            Episode.id.label("episode_id"),
            Episode.runtime.label("ep_runtime"),
            Show.id.label("show_id"),
            Show.name.label("show_name"),
            Show.poster_path.label("show_poster"),
            Show.year.label("show_year"),
            Show.runtime.label("show_runtime"),
            Show.raw_data.label("show_raw"),
        )
        .select_from(WatchHistory)
        .outerjoin(Movie, WatchHistory.movie_id == Movie.id)
        .outerjoin(Episode, WatchHistory.episode_id == Episode.id)
        .outerjoin(Show, Episode.show_id == Show.id)
        .where(WatchHistory.user_id == user_id)
        .order_by(WatchHistory.watched_at.asc())
    )
    return list((await db.execute(stmt)).all())


def _aggregate_genres_and_decades(
    rows: list[Any],
) -> tuple[list[NamedStatBucketOut], list[NamedStatBucketOut]]:
    genre_counts: dict[str, int] = defaultdict(int)
    genre_mins: dict[str, int] = defaultdict(int)
    decade_counts: dict[str, int] = defaultdict(int)
    decade_mins: dict[str, int] = defaultdict(int)

    for r in rows:
        is_movie = r.item_type == "movie"
        mins = (
            int(r.movie_runtime or 110)
            if is_movie
            else int(r.ep_runtime or r.show_runtime or 42)
        )
        raw = r.movie_raw if is_movie else r.show_raw
        year_val = r.movie_year if is_movie else r.show_year

        for g in _extract_genres(raw):
            genre_counts[g] += 1
            genre_mins[g] += mins

        decade = _decade_label(year_val)
        if decade:
            decade_counts[decade] += 1
            decade_mins[decade] += mins

    top_genres = sorted(
        [
            NamedStatBucketOut(name=g, count=c, watch_minutes=genre_mins[g])
            for g, c in genre_counts.items()
        ],
        key=lambda x: (-x.count, -x.watch_minutes, x.name),
    )[:8]

    release_decades = sorted(
        [
            NamedStatBucketOut(name=d, count=c, watch_minutes=decade_mins[d])
            for d, c in decade_counts.items()
        ],
        key=lambda x: x.name,
    )
    return top_genres, release_decades


async def compute_rich_user_stats(db: AsyncSession, user_id: int) -> UserStatsOut:
    base = await compute_user_stats(db, user_id)
    rows = await _fetch_history_rows(db, user_id)

    now_utc = datetime.now(UTC)
    month_keys = _last_12_month_keys(now_utc.date())
    month_buckets: dict[str, dict[str, int]] = {
        f"{y:04d}-{m:02d}": {"minutes": 0, "movies": 0, "episodes": 0}
        for y, m in month_keys
    }
    years_seen: set[int] = {now_utc.year}

    for r in rows:
        dt = ensure_utc(r.watched_at)
        if dt is None:
            continue
        years_seen.add(dt.year)
        mkey = f"{dt.year:04d}-{dt.month:02d}"
        if mkey not in month_buckets:
            continue
        is_movie = r.item_type == "movie"
        mins = (
            int(r.movie_runtime or 110)
            if is_movie
            else int(r.ep_runtime or r.show_runtime or 42)
        )
        month_buckets[mkey]["minutes"] += mins
        if is_movie:
            month_buckets[mkey]["movies"] += 1
        else:
            month_buckets[mkey]["episodes"] += 1

    monthly_watch_time = [
        MonthlyWatchStatOut(
            month=f"{y:04d}-{m:02d}",
            label=f"{month_abbr[m]} {y}",
            watch_minutes=month_buckets[f"{y:04d}-{m:02d}"]["minutes"],
            movies_count=month_buckets[f"{y:04d}-{m:02d}"]["movies"],
            episodes_count=month_buckets[f"{y:04d}-{m:02d}"]["episodes"],
        )
        for y, m in month_keys
    ]

    top_genres, release_decades = _aggregate_genres_and_decades(rows)

    return UserStatsOut(
        **base,
        available_years=sorted(years_seen, reverse=True),
        monthly_watch_time=monthly_watch_time,
        top_genres=top_genres,
        release_decades=release_decades,
    )


async def compute_yearly_stats(
    db: AsyncSession, user_id: int, year: int
) -> YearlyStatsOut:
    rows = await _fetch_history_rows(db, user_id)
    now_utc = datetime.now(UTC)
    years_seen: set[int] = {now_utc.year, year}
    year_rows: list[Any] = []

    for r in rows:
        dt = ensure_utc(r.watched_at)
        if dt is None:
            continue
        years_seen.add(dt.year)
        if dt.year == year:
            year_rows.append(r)

    month_buckets: dict[int, dict[str, int]] = {
        m: {"minutes": 0, "movies": 0, "episodes": 0} for m in range(1, 13)
    }
    active_dates: set[date] = set()
    total_minutes = 0
    movies_watched = 0
    episodes_watched = 0
    unique_shows: set[int] = set()

    movie_agg: dict[int, dict[str, Any]] = {}
    show_agg: dict[int, dict[str, Any]] = {}

    for r in year_rows:
        dt = ensure_utc(r.watched_at)
        if dt is None:
            continue
        active_dates.add(dt.date())
        is_movie = r.item_type == "movie"
        mins = (
            int(r.movie_runtime or 110)
            if is_movie
            else int(r.ep_runtime or r.show_runtime or 42)
        )
        total_minutes += mins
        month_buckets[dt.month]["minutes"] += mins

        if is_movie:
            movies_watched += 1
            month_buckets[dt.month]["movies"] += 1
            if r.movie_id is not None:
                entry = movie_agg.setdefault(
                    r.movie_id,
                    {
                        "item_type": "movie",
                        "title": r.movie_title or "Untitled Movie",
                        "poster_path": r.movie_poster or "",
                        "plays": 0,
                        "watch_minutes": 0,
                        "local_id": r.movie_id,
                    },
                )
                entry["plays"] += 1
                entry["watch_minutes"] += mins
        else:
            episodes_watched += 1
            month_buckets[dt.month]["episodes"] += 1
            if r.show_id is not None:
                unique_shows.add(r.show_id)
                entry = show_agg.setdefault(
                    r.show_id,
                    {
                        "item_type": "show",
                        "title": r.show_name or "Untitled Show",
                        "poster_path": r.show_poster or "",
                        "plays": 0,
                        "watch_minutes": 0,
                        "local_id": r.show_id,
                    },
                )
                entry["plays"] += 1
                entry["watch_minutes"] += mins

    monthly_watch_time = [
        MonthlyWatchStatOut(
            month=f"{year:04d}-{m:02d}",
            label=month_abbr[m],
            watch_minutes=month_buckets[m]["minutes"],
            movies_count=month_buckets[m]["movies"],
            episodes_count=month_buckets[m]["episodes"],
        )
        for m in range(1, 13)
    ]

    best_month = max(
        monthly_watch_time,
        key=lambda item: (item.watch_minutes, item.movies_count + item.episodes_count),
        default=None,
    )
    if best_month is not None and best_month.watch_minutes == 0:
        best_month = None

    top_genres, release_decades = _aggregate_genres_and_decades(year_rows)

    top_movies = [
        YearInReviewTopItemOut(**item)
        for item in sorted(
            movie_agg.values(),
            key=lambda x: (-x["plays"], -x["watch_minutes"], x["title"]),
        )[:5]
    ]
    top_shows = [
        YearInReviewTopItemOut(**item)
        for item in sorted(
            show_agg.values(),
            key=lambda x: (-x["plays"], -x["watch_minutes"], x["title"]),
        )[:5]
    ]

    return YearlyStatsOut(
        year=year,
        available_years=sorted(years_seen, reverse=True),
        total_watch_minutes=total_minutes,
        movies_watched=movies_watched,
        episodes_watched=episodes_watched,
        unique_shows_watched=len(unique_shows),
        active_days=len(active_dates),
        longest_streak_days=_longest_streak(active_dates),
        top_month=best_month,
        monthly_watch_time=monthly_watch_time,
        top_genres=top_genres,
        release_decades=release_decades,
        top_movies=top_movies,
        top_shows=top_shows,
    )
