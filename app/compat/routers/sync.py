from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.compat.deps import trakt_current_user, trakt_headers
from app.compat.ids import (
    episode_to_trakt,
    movie_to_trakt,
    resolve_episode,
    resolve_movie,
    resolve_show,
    show_to_trakt,
)
from app.compat.pagination import PaginationParams, set_pagination_headers
from app.compat.schemas import SyncItemsIn, format_trakt_datetime
from app.database import get_db
from app.deps import get_tmdb_client
from app.models import (
    Episode,
    Movie,
    PlaybackProgress,
    Rating,
    Season,
    Show,
    User,
    UserActivity,
    WatchHistory,
    WatchlistItem,
    utcnow,
)
from app.services.auth_service import ensure_utc
from app.services.tmdb_client import TMDBClient
from app.services.tracking_service import HistoryService, touch_activity

router = APIRouter(
    prefix="/sync",
    tags=["compat-sync"],
    dependencies=[Depends(trakt_headers)],
)


def _ts(dt: datetime | None) -> str | None:
    return format_trakt_datetime(dt)


@router.get("/last_activities")
async def last_activities(
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    res = await db.execute(select(UserActivity).where(UserActivity.user_id == user.id))
    act = res.scalar_one_or_none()
    if act is None:
        act = UserActivity(user_id=user.id, all_updated_at=utcnow())
        db.add(act)
        await db.commit()
        await db.refresh(act)

    return {
        "all": _ts(act.all_updated_at),
        "movies": {
            "watched_at": _ts(act.movies_watched_at),
            "collected_at": None,
            "rated_at": _ts(act.movies_rated_at),
            "watchlisted_at": _ts(act.movies_watchlisted_at),
            "favorited_at": None,
            "commented_at": None,
            "paused_at": _ts(act.movies_paused_at),
            "hidden_at": None,
        },
        "episodes": {
            "watched_at": _ts(act.episodes_watched_at),
            "collected_at": None,
            "rated_at": _ts(act.episodes_rated_at),
            "watchlisted_at": _ts(act.episodes_watchlisted_at),
            "favorited_at": None,
            "commented_at": None,
            "paused_at": _ts(act.episodes_paused_at),
            "hidden_at": None,
        },
        "shows": {
            "rated_at": _ts(act.shows_rated_at),
            "watchlisted_at": _ts(act.shows_watchlisted_at),
            "favorited_at": None,
            "commented_at": None,
            "hidden_at": None,
        },
        "seasons": {
            "rated_at": _ts(act.seasons_rated_at),
            "watchlisted_at": _ts(act.seasons_watchlisted_at),
            "commented_at": None,
            "hidden_at": None,
        },
        "comments": {"liked_at": None},
        "lists": {"liked_at": None, "updated_at": None, "commented_at": None},
        "watchlist": {"updated_at": _ts(act.all_updated_at)},
        "account": {"settings_at": _ts(user.created_at), "followed_at": None},
    }


async def _query_history(
    db: AsyncSession,
    user: User,
    response: Response,
    pagination: PaginationParams,
    item_type: str | None = None,
    item_id: int | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    extended: str | None = None,
) -> list[dict[str, Any]]:
    stmt = (
        select(WatchHistory)
        .options(
            selectinload(WatchHistory.movie),
            selectinload(WatchHistory.episode).selectinload(Episode.show),
        )
        .where(WatchHistory.user_id == user.id)
    )
    count_stmt = select(func.count(WatchHistory.id)).where(WatchHistory.user_id == user.id)

    if item_type in ("movies", "movie"):
        stmt = stmt.where(WatchHistory.item_type == "movie")
        count_stmt = count_stmt.where(WatchHistory.item_type == "movie")
        if item_id is not None:
            stmt = stmt.where(WatchHistory.movie_id == item_id)
            count_stmt = count_stmt.where(WatchHistory.movie_id == item_id)
    elif item_type in ("episodes", "episode"):
        stmt = stmt.where(WatchHistory.item_type == "episode")
        count_stmt = count_stmt.where(WatchHistory.item_type == "episode")
        if item_id is not None:
            stmt = stmt.where(WatchHistory.episode_id == item_id)
            count_stmt = count_stmt.where(WatchHistory.episode_id == item_id)
    elif item_type in ("shows", "show") and item_id is not None:
        stmt = stmt.join(Episode, WatchHistory.episode_id == Episode.id).where(
            WatchHistory.item_type == "episode", Episode.show_id == item_id
        )
        count_stmt = (
            count_stmt.select_from(WatchHistory)
            .join(Episode, WatchHistory.episode_id == Episode.id)
            .where(WatchHistory.item_type == "episode", Episode.show_id == item_id)
        )

    if start_at is not None:
        s_utc = ensure_utc(start_at)
        stmt = stmt.where(WatchHistory.watched_at >= s_utc)
        count_stmt = count_stmt.where(WatchHistory.watched_at >= s_utc)
    if end_at is not None:
        e_utc = ensure_utc(end_at)
        stmt = stmt.where(WatchHistory.watched_at <= e_utc)
        count_stmt = count_stmt.where(WatchHistory.watched_at <= e_utc)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (
        await db.execute(
            stmt.order_by(WatchHistory.watched_at.desc(), WatchHistory.id.desc())
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()

    out: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "id": row.id,
            "watched_at": format_trakt_datetime(row.watched_at),
            "action": row.action,
            "type": row.item_type,
        }
        if row.item_type == "movie" and row.movie is not None:
            item["movie"] = movie_to_trakt(row.movie, extended=extended)
        elif row.item_type == "episode" and row.episode is not None:
            item["episode"] = episode_to_trakt(row.episode, extended=extended)
            if row.episode.show is not None:
                item["show"] = show_to_trakt(row.episode.show, extended=extended)
        out.append(item)

    set_pagination_headers(response, pagination.page, pagination.limit, total)
    return out


@router.get("/history")
async def get_history(
    response: Response,
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _query_history(
        db, user, response, pagination, start_at=start_at, end_at=end_at, extended=extended
    )


@router.get("/history/{item_type}")
async def get_history_by_type(
    item_type: str,
    response: Response,
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    if item_type not in ("movies", "shows", "seasons", "episodes"):
        raise HTTPException(status_code=400, detail="Unsupported history type")
    return await _query_history(
        db,
        user,
        response,
        pagination,
        item_type=item_type,
        start_at=start_at,
        end_at=end_at,
        extended=extended,
    )


@router.get("/history/{item_type}/{item_id}")
async def get_history_by_item(
    item_type: str,
    item_id: int,
    response: Response,
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _query_history(
        db,
        user,
        response,
        pagination,
        item_type=item_type,
        item_id=item_id,
        start_at=start_at,
        end_at=end_at,
        extended=extended,
    )


@router.post("/history")
async def add_history(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    added = {"movies": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
    }
    svc = HistoryService(db, user.id)

    for m in body.movies:
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        await svc.add_movie(movie, m.watched_at)
        added["movies"] += 1

    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        added["episodes"] += await svc.add_show_selection(show, s.seasons, s.watched_at)

    for e in body.episodes:
        if e.ids is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        await svc.add_episode(ep, e.watched_at)
        added["episodes"] += 1

    await db.commit()
    return {"added": added, "not_found": not_found}


@router.post("/history/remove")
async def remove_history(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    deleted = {"movies": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
        "ids": [],
    }
    svc = HistoryService(db, user.id)

    if body.ids:
        m_del, e_del = await svc.remove_history_by_ids(body.ids)
        deleted["movies"] += m_del
        deleted["episodes"] += e_del

    for m in body.movies:
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        deleted["movies"] += await svc.remove_history_for_movie(movie.id)

    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        ep_res = await db.execute(select(Episode.id).where(Episode.show_id == show.id))
        ep_ids = list(ep_res.scalars().all())
        deleted["episodes"] += await svc.remove_history_for_episodes(ep_ids, show.id)

    for e in body.episodes:
        if e.ids is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        deleted["episodes"] += await svc.remove_history_for_episodes([ep.id], ep.show_id)

    await db.commit()
    return {"deleted": deleted, "not_found": not_found}


@router.get("/watched/movies")
async def watched_movies(
    response: Response,
    extended: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    total = int(
        (
            await db.execute(
                select(func.count(func.distinct(WatchHistory.movie_id))).where(
                    WatchHistory.user_id == user.id, WatchHistory.item_type == "movie"
                )
            )
        ).scalar_one()
        or 0
    )
    res = await db.execute(
        select(
            WatchHistory.movie_id,
            func.count(WatchHistory.id).label("plays"),
            func.max(WatchHistory.watched_at).label("last_watched_at"),
        )
        .where(WatchHistory.user_id == user.id, WatchHistory.item_type == "movie")
        .group_by(WatchHistory.movie_id)
        .order_by(func.max(WatchHistory.watched_at).desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    rows = res.all()
    movie_ids = [r.movie_id for r in rows if r.movie_id is not None]
    if not movie_ids:
        set_pagination_headers(response, page, limit, total)
        return []
    m_res = await db.execute(select(Movie).where(Movie.id.in_(movie_ids)))
    movies_by_id = {m.id: m for m in m_res.scalars().all()}
    out = []
    for row in rows:
        movie = movies_by_id.get(row.movie_id)
        if movie is None:
            continue
        out.append(
            {
                "plays": int(row.plays),
                "last_watched_at": format_trakt_datetime(row.last_watched_at),
                "last_updated_at": format_trakt_datetime(row.last_watched_at),
                "movie": movie_to_trakt(movie, extended=extended),
            }
        )
    set_pagination_headers(response, page, limit, total)
    return out


@router.get("/watched/shows")
async def watched_shows(
    response: Response,
    extended: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    total = int(
        (
            await db.execute(
                select(func.count(func.distinct(Episode.show_id)))
                .select_from(WatchHistory)
                .join(Episode, WatchHistory.episode_id == Episode.id)
                .where(WatchHistory.user_id == user.id, WatchHistory.item_type == "episode")
            )
        ).scalar_one()
        or 0
    )
    paged_show_rows = (
        await db.execute(
            select(Episode.show_id)
            .select_from(WatchHistory)
            .join(Episode, WatchHistory.episode_id == Episode.id)
            .where(WatchHistory.user_id == user.id, WatchHistory.item_type == "episode")
            .group_by(Episode.show_id)
            .order_by(func.max(WatchHistory.watched_at).desc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
    ).scalars().all()
    if not paged_show_rows:
        set_pagination_headers(response, page, limit, total)
        return []

    res = await db.execute(
        select(
            Episode.show_id,
            Episode.season_number,
            Episode.episode_number,
            func.count(WatchHistory.id).label("plays"),
            func.max(WatchHistory.watched_at).label("last_watched_at"),
        )
        .select_from(WatchHistory)
        .join(Episode, WatchHistory.episode_id == Episode.id)
        .where(
            WatchHistory.user_id == user.id,
            WatchHistory.item_type == "episode",
            Episode.show_id.in_(list(paged_show_rows)),
        )
        .group_by(Episode.show_id, Episode.season_number, Episode.episode_number)
    )
    rows = res.all()
    s_res = await db.execute(select(Show).where(Show.id.in_(list(paged_show_rows))))
    shows_by_id = {s.id: s for s in s_res.scalars().all()}

    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        show = shows_by_id.get(row.show_id)
        if show is None:
            continue
        entry = grouped.setdefault(
            row.show_id,
            {
                "plays": 0,
                "last_watched_at": None,
                "last_updated_at": None,
                "reset_at": None,
                "show": show_to_trakt(show, extended=extended),
                "_seasons": {},
            },
        )
        plays = int(row.plays)
        entry["plays"] += plays
        dt = ensure_utc(row.last_watched_at)
        if dt and (entry["last_watched_at"] is None or dt > entry["last_watched_at"]):
            entry["last_watched_at"] = dt
            entry["last_updated_at"] = dt
        seasons_map: dict[int, list[dict[str, Any]]] = entry["_seasons"]
        seasons_map.setdefault(row.season_number, []).append(
            {
                "number": row.episode_number,
                "plays": plays,
                "last_watched_at": format_trakt_datetime(dt),
            }
        )

    out = []
    for sid in paged_show_rows:
        entry = grouped.get(sid)
        if entry is None:
            continue
        seasons_map = entry.pop("_seasons")
        entry["last_watched_at"] = format_trakt_datetime(entry["last_watched_at"])
        entry["last_updated_at"] = format_trakt_datetime(entry["last_updated_at"])
        entry["seasons"] = [
            {
                "number": s_num,
                "episodes": sorted(eps, key=lambda e: e["number"]),
            }
            for s_num, eps in sorted(seasons_map.items())
        ]
        out.append(entry)
    set_pagination_headers(response, page, limit, total)
    return out


async def _get_watchlist(
    db: AsyncSession,
    user: User,
    response: Response,
    pagination: PaginationParams,
    item_type: str | None = None,
    extended: str | None = None,
) -> list[dict[str, Any]]:
    stmt = (
        select(WatchlistItem)
        .options(
            selectinload(WatchlistItem.movie),
            selectinload(WatchlistItem.show),
            selectinload(WatchlistItem.episode).selectinload(Episode.show),
        )
        .where(WatchlistItem.user_id == user.id)
    )
    count_stmt = select(func.count(WatchlistItem.id)).where(WatchlistItem.user_id == user.id)
    type_map = {
        "movies": "movie",
        "shows": "show",
        "seasons": "season",
        "episodes": "episode",
    }
    if item_type:
        mapped = type_map.get(item_type)
        if mapped is None:
            raise HTTPException(status_code=400, detail="Unsupported watchlist type")
        stmt = stmt.where(WatchlistItem.item_type == mapped)
        count_stmt = count_stmt.where(WatchlistItem.item_type == mapped)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (
        await db.execute(
            stmt.order_by(WatchlistItem.rank, WatchlistItem.listed_at.desc())
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()

    out = []
    for row in rows:
        item: dict[str, Any] = {
            "rank": row.rank,
            "id": row.id,
            "listed_at": format_trakt_datetime(row.listed_at),
            "notes": row.notes,
            "type": row.item_type,
        }
        if row.item_type == "movie" and row.movie:
            item["movie"] = movie_to_trakt(row.movie, extended=extended)
        elif row.item_type == "show" and row.show:
            item["show"] = show_to_trakt(row.show, extended=extended)
        elif row.item_type == "episode" and row.episode:
            item["episode"] = episode_to_trakt(row.episode, extended=extended)
            if row.episode.show:
                item["show"] = show_to_trakt(row.episode.show, extended=extended)
        out.append(item)
    set_pagination_headers(response, pagination.page, pagination.limit, total)
    return out


@router.get("/watchlist")
async def get_watchlist(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_watchlist(db, user, response, pagination, extended=extended)


@router.get("/watchlist/{item_type}")
async def get_watchlist_by_type(
    item_type: str,
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_watchlist(
        db, user, response, pagination, item_type=item_type, extended=extended
    )


@router.post("/watchlist")
async def add_watchlist(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    added = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
    existing = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
    }
    max_rank = int(
        (
            await db.execute(
                select(func.coalesce(func.max(WatchlistItem.rank), 0)).where(
                    WatchlistItem.user_id == user.id
                )
            )
        ).scalar_one()
        or 0
    )

    for m in body.movies:
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        chk = await db.execute(
            select(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "movie",
                WatchlistItem.movie_id == movie.id,
            )
        )
        if chk.scalar_one_or_none() is not None:
            existing["movies"] += 1
            continue
        max_rank += 1
        db.add(
            WatchlistItem(
                user_id=user.id,
                item_type="movie",
                movie_id=movie.id,
                rank=max_rank,
                listed_at=ensure_utc(m.listed_at) or utcnow(),
                notes=m.notes,
            )
        )
        added["movies"] += 1
        await touch_activity(db, user.id, "movies_watchlisted_at")

    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        chk = await db.execute(
            select(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "show",
                WatchlistItem.show_id == show.id,
            )
        )
        if chk.scalar_one_or_none() is not None:
            existing["shows"] += 1
            continue
        max_rank += 1
        db.add(
            WatchlistItem(
                user_id=user.id,
                item_type="show",
                show_id=show.id,
                rank=max_rank,
                listed_at=ensure_utc(s.listed_at) or utcnow(),
                notes=s.notes,
            )
        )
        added["shows"] += 1
        await touch_activity(db, user.id, "shows_watchlisted_at")

    for e in body.episodes:
        if e.ids is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        chk = await db.execute(
            select(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "episode",
                WatchlistItem.episode_id == ep.id,
            )
        )
        if chk.scalar_one_or_none() is not None:
            existing["episodes"] += 1
            continue
        max_rank += 1
        db.add(
            WatchlistItem(
                user_id=user.id,
                item_type="episode",
                episode_id=ep.id,
                rank=max_rank,
                listed_at=ensure_utc(e.listed_at) or utcnow(),
                notes=e.notes,
            )
        )
        added["episodes"] += 1
        await touch_activity(db, user.id, "episodes_watchlisted_at")

    await db.commit()
    return {"added": added, "existing": existing, "not_found": not_found}


@router.post("/watchlist/remove")
async def remove_watchlist(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    deleted = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
    }
    for m in body.movies:
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "movie",
                WatchlistItem.movie_id == movie.id,
            )
        )
        deleted["movies"] += res.rowcount or 0
    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "show",
                WatchlistItem.show_id == show.id,
            )
        )
        deleted["shows"] += res.rowcount or 0
    for e in body.episodes:
        if e.ids is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(WatchlistItem).where(
                WatchlistItem.user_id == user.id,
                WatchlistItem.item_type == "episode",
                WatchlistItem.episode_id == ep.id,
            )
        )
        deleted["episodes"] += res.rowcount or 0
    await db.commit()
    return {"deleted": deleted, "not_found": not_found}


async def _get_ratings(
    db: AsyncSession,
    user: User,
    response: Response,
    pagination: PaginationParams,
    item_type: str | None = None,
    extended: str | None = None,
) -> list[dict[str, Any]]:
    stmt = (
        select(Rating)
        .options(
            selectinload(Rating.movie),
            selectinload(Rating.show),
            selectinload(Rating.episode).selectinload(Episode.show),
        )
        .where(Rating.user_id == user.id)
    )
    count_stmt = select(func.count(Rating.id)).where(Rating.user_id == user.id)
    type_map = {
        "movies": "movie",
        "shows": "show",
        "seasons": "season",
        "episodes": "episode",
    }
    if item_type:
        mapped = type_map.get(item_type)
        if mapped is None:
            raise HTTPException(status_code=400, detail="Unsupported ratings type")
        stmt = stmt.where(Rating.item_type == mapped)
        count_stmt = count_stmt.where(Rating.item_type == mapped)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (
        await db.execute(
            stmt.order_by(Rating.rated_at.desc())
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()

    out = []
    for row in rows:
        item: dict[str, Any] = {
            "rated_at": format_trakt_datetime(row.rated_at),
            "rating": row.rating,
            "type": row.item_type,
        }
        if row.item_type == "movie" and row.movie:
            item["movie"] = movie_to_trakt(row.movie, extended=extended)
        elif row.item_type == "show" and row.show:
            item["show"] = show_to_trakt(row.show, extended=extended)
        elif row.item_type == "episode" and row.episode:
            item["episode"] = episode_to_trakt(row.episode, extended=extended)
            if row.episode.show:
                item["show"] = show_to_trakt(row.episode.show, extended=extended)
        out.append(item)
    set_pagination_headers(response, pagination.page, pagination.limit, total)
    return out


@router.get("/ratings")
async def get_ratings(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_ratings(db, user, response, pagination, extended=extended)


@router.get("/ratings/{item_type}")
async def get_ratings_by_type(
    item_type: str,
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_ratings(
        db, user, response, pagination, item_type=item_type, extended=extended
    )


@router.post("/ratings")
async def add_ratings(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    added = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
    }

    async def _upsert(
        item_type: str,
        fk_field: str,
        item_id: int,
        rating_val: int,
        rated_at: datetime | None,
    ) -> None:
        col = getattr(Rating, fk_field)
        res = await db.execute(
            select(Rating).where(
                Rating.user_id == user.id, Rating.item_type == item_type, col == item_id
            )
        )
        obj = res.scalar_one_or_none()
        dt = ensure_utc(rated_at) or utcnow()
        if obj is None:
            obj = Rating(
                user_id=user.id,
                item_type=item_type,
                rating=rating_val,
                rated_at=dt,
                **{fk_field: item_id},
            )
            db.add(obj)
        else:
            obj.rating = rating_val
            obj.rated_at = dt

    for m in body.movies:
        if m.rating is None:
            continue
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        await _upsert("movie", "movie_id", movie.id, m.rating, m.rated_at)
        added["movies"] += 1
        await touch_activity(db, user.id, "movies_rated_at")

    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        if s.rating is not None:
            await _upsert("show", "show_id", show.id, s.rating, s.rated_at)
            added["shows"] += 1
            await touch_activity(db, user.id, "shows_rated_at")
        for season_item in s.seasons or []:
            if season_item.number is None:
                continue
            s_res = await db.execute(
                select(Season).where(
                    Season.show_id == show.id,
                    Season.tmdb_season_number == season_item.number,
                )
            )
            season_obj = s_res.scalar_one_or_none()
            if season_obj and season_item.rating is not None:
                await _upsert(
                    "season", "season_id", season_obj.id, season_item.rating, season_item.rated_at
                )
                added["seasons"] += 1
                await touch_activity(db, user.id, "seasons_rated_at")
            for ep_item in season_item.episodes or []:
                if ep_item.number is None or ep_item.rating is None:
                    continue
                ep = await resolve_episode(
                    db,
                    ep_item.ids,
                    tmdb=tmdb,
                    show=show,
                    season_number=season_item.number,
                    episode_number=ep_item.number,
                )
                if ep:
                    await _upsert(
                        "episode", "episode_id", ep.id, ep_item.rating, ep_item.rated_at
                    )
                    added["episodes"] += 1
                    await touch_activity(db, user.id, "episodes_rated_at")

    for e in body.episodes:
        if e.rating is None or e.ids is None:
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        await _upsert("episode", "episode_id", ep.id, e.rating, e.rated_at)
        added["episodes"] += 1
        await touch_activity(db, user.id, "episodes_rated_at")

    await db.commit()
    return {"added": added, "not_found": not_found}


@router.post("/ratings/remove")
async def remove_ratings(
    body: SyncItemsIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    deleted = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
    not_found: dict[str, list[Any]] = {
        "movies": [],
        "shows": [],
        "seasons": [],
        "episodes": [],
        "people": [],
    }
    for m in body.movies:
        movie = await resolve_movie(db, m.ids, tmdb=tmdb)
        if movie is None:
            not_found["movies"].append(m.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(Rating).where(
                Rating.user_id == user.id,
                Rating.item_type == "movie",
                Rating.movie_id == movie.id,
            )
        )
        deleted["movies"] += res.rowcount or 0
    for s in body.shows:
        show = await resolve_show(db, s.ids, tmdb=tmdb)
        if show is None:
            not_found["shows"].append(s.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(Rating).where(
                Rating.user_id == user.id, Rating.item_type == "show", Rating.show_id == show.id
            )
        )
        deleted["shows"] += res.rowcount or 0
    for e in body.episodes:
        if e.ids is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        ep = await resolve_episode(db, e.ids, tmdb=tmdb)
        if ep is None:
            not_found["episodes"].append(e.model_dump(exclude_none=True))
            continue
        res = await db.execute(
            delete(Rating).where(
                Rating.user_id == user.id,
                Rating.item_type == "episode",
                Rating.episode_id == ep.id,
            )
        )
        deleted["episodes"] += res.rowcount or 0
    await db.commit()
    return {"deleted": deleted, "not_found": not_found}


async def _get_playback(
    db: AsyncSession, user: User, item_type: str | None = None
) -> list[dict[str, Any]]:
    stmt = (
        select(PlaybackProgress)
        .options(
            selectinload(PlaybackProgress.movie),
            selectinload(PlaybackProgress.episode).selectinload(Episode.show),
        )
        .where(PlaybackProgress.user_id == user.id)
        .order_by(PlaybackProgress.paused_at.desc())
    )
    if item_type in ("movies", "movie"):
        stmt = stmt.where(PlaybackProgress.item_type == "movie")
    elif item_type in ("episodes", "episode"):
        stmt = stmt.where(PlaybackProgress.item_type == "episode")
    elif item_type is not None:
        raise HTTPException(status_code=400, detail="Unsupported playback type")

    rows = (await db.execute(stmt)).scalars().all()
    out = []
    for row in rows:
        item: dict[str, Any] = {
            "progress": row.progress,
            "paused_at": format_trakt_datetime(row.paused_at),
            "id": row.id,
            "type": row.item_type,
        }
        if row.item_type == "movie" and row.movie:
            item["movie"] = movie_to_trakt(row.movie)
        elif row.item_type == "episode" and row.episode:
            item["episode"] = episode_to_trakt(row.episode)
            if row.episode.show:
                item["show"] = show_to_trakt(row.episode.show)
        out.append(item)
    return out


@router.get("/playback")
async def get_playback(
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_playback(db, user)


@router.get("/playback/{item_type}")
async def get_playback_by_type(
    item_type: str,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await _get_playback(db, user, item_type=item_type)


@router.delete("/playback/{playback_id}", status_code=204)
async def delete_playback(
    playback_id: int,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    res = await db.execute(
        delete(PlaybackProgress).where(
            PlaybackProgress.id == playback_id, PlaybackProgress.user_id == user.id
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Playback item not found")
    await db.commit()


@router.get("/collection")
@router.get("/collection/{item_type}")
async def get_collection_stub(
    item_type: str | None = None,
    user: User = Depends(trakt_current_user),
) -> list[dict[str, Any]]:
    return []


@router.post("/collection")
async def add_collection_stub(
    user: User = Depends(trakt_current_user),
) -> dict[str, Any]:
    return {
        "added": {"movies": 0, "episodes": 0},
        "updated": {"movies": 0, "episodes": 0},
        "existing": {"movies": 0, "episodes": 0},
        "not_found": {"movies": [], "shows": [], "seasons": [], "episodes": [], "people": []},
    }
