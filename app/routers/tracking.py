from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user
from app.models import (
    Episode,
    Movie,
    Rating,
    Season,
    Show,
    User,
    UserShowProgress,
    WatchHistory,
    WatchlistItem,
    utcnow,
)
from app.schemas import (
    EpisodeOut,
    HistoryEntryUpdateIn,
    MovieOut,
    MyMovieItemOut,
    MyShowItemOut,
    PaginatedOut,
    RatingIn,
    RatingOut,
    ShowHiddenOut,
    ShowOut,
    ShowProgressOut,
    WatchEpisodeIn,
    WatchHistoryItemOut,
    WatchlistAddIn,
    WatchlistItemOut,
    WatchMovieIn,
    WatchSeasonIn,
    WatchShowIn,
    build_paginated,
)
from app.services.auth_service import ensure_utc
from app.services.tracking_service import (
    HistoryService,
    get_next_episodes_for_shows,
    resolve_watched_at,
    touch_activity,
)

_MIN_UTC_DT = datetime(1970, 1, 1, tzinfo=UTC)

router = APIRouter(prefix="/api/v1/tracking", tags=["tracking"])


async def _filter_unwatched_episodes(
    db: AsyncSession, user_id: int, episodes: list[Episode]
) -> list[Episode]:
    if not episodes:
        return []
    ep_ids = [e.id for e in episodes]
    watched_ids: set[int] = set()
    for start in range(0, len(ep_ids), 500):
        chunk = ep_ids[start : start + 500]
        rows = (
            await db.execute(
                select(WatchHistory.episode_id).where(
                    WatchHistory.user_id == user_id,
                    WatchHistory.item_type == "episode",
                    WatchHistory.episode_id.in_(chunk),
                )
            )
        ).scalars().all()
        watched_ids.update(rows)
    return [ep for ep in episodes if ep.id not in watched_ids]


@router.post("/episodes/{episode_id}/watch")
async def watch_episode(
    episode_id: int,
    body: WatchEpisodeIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    from datetime import date

    res = await db.execute(select(Episode).where(Episode.id == episode_id))
    episode = res.scalar_one_or_none()
    if episode is None:
        raise HTTPException(status_code=404, detail="Episode not found")

    watched_at = body.watched_at if body else None
    mark_prev_in_season = bool(body and body.mark_previous_in_season)
    mark_prev_seasons = bool(body and body.mark_previous_seasons)

    svc = HistoryService(db, user.id)
    batch: list[tuple[Episode, object]] = []

    if mark_prev_in_season or mark_prev_seasons:
        today = date.today()
        show_eps_res = await db.execute(
            select(Episode)
            .where(Episode.show_id == episode.show_id)
            .order_by(Episode.season_number.asc(), Episode.episode_number.asc())
        )
        all_eps = list(show_eps_res.scalars().all())
        candidates: list[Episode] = []
        for candidate in all_eps:
            if candidate.id == episode.id:
                continue
            if candidate.air_date is not None and candidate.air_date > today:
                continue
            if mark_prev_seasons and 0 < candidate.season_number < episode.season_number:
                candidates.append(candidate)
            elif (
                mark_prev_in_season
                and candidate.season_number == episode.season_number
                and candidate.episode_number < episode.episode_number
            ):
                candidates.append(candidate)

        unwatched_prior = await _filter_unwatched_episodes(db, user.id, candidates)
        batch.extend((ep_item, watched_at) for ep_item in unwatched_prior)

    batch.append((episode, watched_at))
    entries = await svc.add_episodes_bulk(batch, recompute_show_ids={episode.show_id})
    entry = entries[-1]
    progress = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == episode.show_id,
            )
        )
    ).scalar_one()
    await db.commit()
    return {
        "history_id": entry.id,
        "episode_id": episode.id,
        "show_id": episode.show_id,
        "added": len(entries),
        "progress_percent": progress.progress_percent,
        "status": progress.status,
    }


@router.delete("/episodes/{episode_id}/watch", status_code=status.HTTP_200_OK)
async def unwatch_episode(
    episode_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    res = await db.execute(select(Episode).where(Episode.id == episode_id))
    episode = res.scalar_one_or_none()
    if episode is None:
        raise HTTPException(status_code=404, detail="Episode not found")

    svc = HistoryService(db, user.id)
    removed = await svc.remove_history_for_episodes([episode.id], episode.show_id)
    await db.commit()
    return {"removed": removed}


@router.post("/seasons/{season_id}/watch")
async def watch_season(
    season_id: int,
    body: WatchSeasonIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    from datetime import date

    res = await db.execute(
        select(Season).options(selectinload(Season.episodes)).where(Season.id == season_id)
    )
    season = res.scalar_one_or_none()
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found")

    today = date.today()
    eligible_eps = [
        ep
        for ep in sorted(season.episodes, key=lambda e: e.episode_number)
        if ep.air_date is None or ep.air_date <= today
    ]
    watched_at = body.watched_at if body else None
    is_rewatch = bool(body and body.rewatch)
    target_eps = (
        eligible_eps
        if is_rewatch
        else await _filter_unwatched_episodes(db, user.id, eligible_eps)
    )

    svc = HistoryService(db, user.id)
    if target_eps:
        await svc.add_episodes_bulk(
            [(ep, watched_at) for ep in target_eps],
            recompute_show_ids={season.show_id},
        )
    else:
        await svc.recompute_show_progress(season.show_id)

    progress = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == season.show_id,
            )
        )
    ).scalar_one()
    await db.commit()
    return {
        "added": len(target_eps),
        "show_id": season.show_id,
        "progress_percent": progress.progress_percent,
        "status": progress.status,
    }


@router.delete("/seasons/{season_id}/watch", status_code=status.HTTP_200_OK)
async def unwatch_season(
    season_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    res = await db.execute(
        select(Season).options(selectinload(Season.episodes)).where(Season.id == season_id)
    )
    season = res.scalar_one_or_none()
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found")

    ep_ids = [ep.id for ep in season.episodes]
    svc = HistoryService(db, user.id)
    removed = await svc.remove_history_for_episodes(ep_ids, season.show_id)
    if not removed:
        await svc.recompute_show_progress(season.show_id)

    progress = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == season.show_id,
            )
        )
    ).scalar_one()
    await db.commit()
    return {
        "removed": removed,
        "show_id": season.show_id,
        "progress_percent": progress.progress_percent,
        "status": progress.status,
    }


@router.post("/shows/{show_id}/watch")
async def watch_show(
    show_id: int,
    body: WatchShowIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    from datetime import date

    res = await db.execute(select(Show).where(Show.id == show_id))
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    today = date.today()
    ep_res = await db.execute(
        select(Episode)
        .where(
            Episode.show_id == show.id,
            Episode.season_number > 0,
            Episode.air_date.is_not(None),
            Episode.air_date <= today,
        )
        .order_by(Episode.season_number.asc(), Episode.episode_number.asc())
    )
    aired_eps = list(ep_res.scalars().all())
    is_rewatch = bool(body and body.rewatch)
    target_eps = (
        aired_eps if is_rewatch else await _filter_unwatched_episodes(db, user.id, aired_eps)
    )
    watched_at = body.watched_at if body else None

    svc = HistoryService(db, user.id)
    if target_eps:
        await svc.add_episodes_bulk([(ep, watched_at) for ep in target_eps])

    await db.execute(
        delete(WatchlistItem).where(
            WatchlistItem.user_id == user.id,
            WatchlistItem.item_type == "show",
            WatchlistItem.show_id == show.id,
        )
    )
    progress = await svc.recompute_show_progress(show.id)
    await db.commit()
    return {
        "added": len(target_eps),
        "show_id": show.id,
        "progress_percent": progress.progress_percent,
        "status": progress.status,
    }


@router.delete("/shows/{show_id}/watch", status_code=status.HTTP_200_OK)
async def unwatch_show(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    res = await db.execute(select(Show).where(Show.id == show_id))
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    ep_ids = list(
        (await db.execute(select(Episode.id).where(Episode.show_id == show.id)))
        .scalars()
        .all()
    )
    svc = HistoryService(db, user.id)
    removed = await svc.remove_history_for_episodes(ep_ids, show.id)
    if not removed:
        await svc.recompute_show_progress(show.id)

    progress = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == show.id,
            )
        )
    ).scalar_one()
    await db.commit()
    return {
        "removed": removed,
        "show_id": show.id,
        "progress_percent": progress.progress_percent,
        "status": progress.status,
    }


@router.post("/movies/{movie_id}/watch")
async def watch_movie(
    movie_id: int,
    body: WatchMovieIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    res = await db.execute(select(Movie).where(Movie.id == movie_id))
    movie = res.scalar_one_or_none()
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")

    svc = HistoryService(db, user.id)
    entry = await svc.add_movie(movie, body.watched_at if body else None)
    await db.commit()
    return {"history_id": entry.id, "movie_id": movie.id}


@router.delete("/movies/{movie_id}/watch", status_code=status.HTTP_200_OK)
async def unwatch_movie(
    movie_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    res = await db.execute(select(Movie).where(Movie.id == movie_id))
    movie = res.scalar_one_or_none()
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")

    svc = HistoryService(db, user.id)
    removed = await svc.remove_history_for_movie(movie.id)
    await db.commit()
    return {"removed": removed}


@router.get("/my-movies", response_model=PaginatedOut[MyMovieItemOut])
async def get_my_movies(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    q: str | None = Query(default=None, max_length=120),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[MyMovieItemOut]:
    base_where = [
        WatchHistory.user_id == user.id,
        WatchHistory.item_type == "movie",
        WatchHistory.movie_id.is_not(None),
    ]
    count_stmt = select(func.count(func.distinct(WatchHistory.movie_id))).where(*base_where)
    grouped_stmt = (
        select(
            WatchHistory.movie_id,
            func.count(WatchHistory.id).label("plays"),
            func.max(WatchHistory.watched_at).label("last_watched_at"),
        )
        .where(*base_where)
        .group_by(WatchHistory.movie_id)
        .order_by(func.max(WatchHistory.watched_at).desc())
    )
    if q and q.strip():
        like_q = f"%{q.strip()}%"
        count_stmt = count_stmt.join(Movie, WatchHistory.movie_id == Movie.id).where(
            Movie.title.ilike(like_q)
        )
        grouped_stmt = grouped_stmt.join(Movie, WatchHistory.movie_id == Movie.id).where(
            Movie.title.ilike(like_q)
        )

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    offset = (page - 1) * limit
    if total == 0 or offset >= total:
        return build_paginated([], total=total, page=page, limit=limit)

    rows = (
        await db.execute(grouped_stmt.offset(offset).limit(limit))
    ).all()
    movie_ids = [r.movie_id for r in rows if r.movie_id is not None]
    if not movie_ids:
        return build_paginated([], total=total, page=page, limit=limit)

    m_res = await db.execute(select(Movie).where(Movie.id.in_(movie_ids)))
    movies_by_id = {m.id: m for m in m_res.scalars().all()}

    r_res = await db.execute(
        select(Rating.movie_id, Rating.rating).where(
            Rating.user_id == user.id,
            Rating.item_type == "movie",
            Rating.movie_id.in_(movie_ids),
        )
    )
    ratings_by_id = {row.movie_id: row.rating for row in r_res.all()}

    wl_res = await db.execute(
        select(WatchlistItem.movie_id, WatchlistItem.id).where(
            WatchlistItem.user_id == user.id,
            WatchlistItem.item_type == "movie",
            WatchlistItem.movie_id.in_(movie_ids),
        )
    )
    wl_by_id = {row.movie_id: row.id for row in wl_res.all()}

    items: list[MyMovieItemOut] = []
    for row in rows:
        movie = movies_by_id.get(row.movie_id)
        if movie is None:
            continue
        items.append(
            MyMovieItemOut(
                movie=MovieOut.model_validate(movie),
                plays=int(row.plays),
                last_watched_at=row.last_watched_at,
                rating=ratings_by_id.get(movie.id),
                watchlist_id=wl_by_id.get(movie.id),
            )
        )
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/shows/{show_id}/progress", response_model=ShowProgressOut)
async def get_show_progress(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ShowProgressOut:
    res = await db.execute(select(Show).where(Show.id == show_id))
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    svc = HistoryService(db, user.id)
    detail = await svc.get_show_progress_detail(show)
    aired = detail["aired"]
    completed = detail["completed"]
    pct = round(min(100.0, (completed / aired) * 100.0), 2) if aired > 0 else 0.0
    if aired > 0 and completed >= aired:
        prog_status = "completed"
    elif completed > 0:
        prog_status = "watching"
    else:
        prog_status = "plan_to_watch"

    meta_row = (
        await db.execute(
            select(
                select(WatchlistItem.id)
                .where(
                    WatchlistItem.user_id == user.id,
                    WatchlistItem.item_type == "show",
                    WatchlistItem.show_id == show.id,
                )
                .limit(1)
                .scalar_subquery()
                .label("watchlist_id"),
                select(Rating.rating)
                .where(
                    Rating.user_id == user.id,
                    Rating.item_type == "show",
                    Rating.show_id == show.id,
                )
                .order_by(Rating.rated_at.desc())
                .limit(1)
                .scalar_subquery()
                .label("rating_val"),
            )
        )
    ).one()
    watchlist_id = meta_row.watchlist_id
    rating_val = meta_row.rating_val

    return ShowProgressOut(
        show_id=show.id,
        episodes_watched=completed,
        aired_episodes=aired,
        total_episodes=show.total_episodes,
        progress_percent=pct,
        status=prog_status,
        hidden=detail["hidden"],
        last_watched_at=detail["last_watched_at"],
        next_episode=(
            EpisodeOut.model_validate(detail["next_episode"])
            if detail["next_episode"] is not None
            else None
        ),
        watched_episode_ids=detail["watched_episode_ids"],
        episode_plays=detail["episode_plays"],
        watchlist_id=watchlist_id,
        rating=rating_val,
    )


async def _hydrate_my_show_items(
    db: AsyncSession,
    user_id: int,
    rows: list[UserShowProgress],
    next_ep_map: dict[int, Episode | None] | None = None,
) -> list[MyShowItemOut]:
    show_ids = [prog.show_id for prog in rows if prog.show is not None]
    if next_ep_map is None:
        next_ep_map = await get_next_episodes_for_shows(db, user_id, show_ids)
    wl_show_map: dict[int, int] = {}
    if show_ids:
        wl_show_rows = (
            await db.execute(
                select(WatchlistItem.show_id, WatchlistItem.id).where(
                    WatchlistItem.user_id == user_id,
                    WatchlistItem.item_type == "show",
                    WatchlistItem.show_id.in_(show_ids),
                )
            )
        ).all()
        wl_show_map = {row.show_id: row.id for row in wl_show_rows if row.show_id is not None}

    items: list[MyShowItemOut] = []
    for prog in rows:
        if prog.show is None:
            continue
        next_ep = next_ep_map.get(prog.show.id)
        items.append(
            MyShowItemOut(
                show=ShowOut.model_validate(prog.show),
                progress=ShowProgressOut(
                    show_id=prog.show.id,
                    episodes_watched=prog.episodes_watched,
                    aired_episodes=prog.aired_episodes,
                    total_episodes=prog.show.total_episodes,
                    progress_percent=prog.progress_percent,
                    status=prog.status,
                    hidden=prog.hidden,
                    last_watched_at=prog.last_watched_at,
                    next_episode=(
                        EpisodeOut.model_validate(next_ep) if next_ep is not None else None
                    ),
                    watchlist_id=wl_show_map.get(prog.show.id),
                ),
            )
        )
    return items


@router.post("/shows/{show_id}/hide", response_model=ShowHiddenOut)
async def hide_show(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ShowHiddenOut:
    """Mark a show as hidden/dropped from Up Next and active show tracking."""
    show_exists = (
        await db.execute(select(Show.id).where(Show.id == show_id))
    ).scalar_one_or_none()
    if show_exists is None:
        raise HTTPException(status_code=404, detail="Show not found")

    prog = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == show_id,
            )
        )
    ).scalar_one_or_none()
    if prog is None:
        prog = await HistoryService(db, user.id).recompute_show_progress(show_id)
    prog.hidden = True
    await touch_activity(db, user.id)
    await db.commit()
    return ShowHiddenOut(show_id=show_id, hidden=True, status=prog.status)


@router.delete("/shows/{show_id}/hide", response_model=ShowHiddenOut)
async def unhide_show(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ShowHiddenOut:
    """Restore a previously hidden/dropped show back to Up Next and active tracking."""
    show_exists = (
        await db.execute(select(Show.id).where(Show.id == show_id))
    ).scalar_one_or_none()
    if show_exists is None:
        raise HTTPException(status_code=404, detail="Show not found")

    prog = (
        await db.execute(
            select(UserShowProgress).where(
                UserShowProgress.user_id == user.id,
                UserShowProgress.show_id == show_id,
            )
        )
    ).scalar_one_or_none()
    status_val = "plan_to_watch"
    if prog is not None:
        prog.hidden = False
        status_val = prog.status
        await touch_activity(db, user.id)
        await db.commit()
    return ShowHiddenOut(show_id=show_id, hidden=False, status=status_val)


@router.get("/up-next", response_model=PaginatedOut[MyShowItemOut])
async def get_up_next(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    sort: str = Query(default="last_watched", pattern=r"^(last_watched|air_date)$"),
    q: str | None = Query(default=None, max_length=120),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[MyShowItemOut]:
    """Return active non-dropped shows that have a next aired unwatched episode."""
    stmt = (
        select(UserShowProgress)
        .options(selectinload(UserShowProgress.show))
        .where(
            UserShowProgress.user_id == user.id,
            UserShowProgress.hidden.is_(False),
            UserShowProgress.episodes_watched > 0,
        )
    )
    if q and q.strip():
        like_q = f"%{q.strip()}%"
        stmt = stmt.join(Show, UserShowProgress.show_id == Show.id).where(
            Show.name.ilike(like_q)
        )

    rows = list((await db.execute(stmt)).scalars().all())
    show_ids = [prog.show_id for prog in rows if prog.show is not None]
    next_ep_map = await get_next_episodes_for_shows(db, user.id, show_ids)

    active_pairs: list[tuple[UserShowProgress, Episode]] = []
    for prog in rows:
        if prog.show is None:
            continue
        next_ep = next_ep_map.get(prog.show.id)
        if next_ep is not None:
            active_pairs.append((prog, next_ep))

    if sort == "air_date":
        active_pairs.sort(
            key=lambda pair: (
                pair[1].air_date or date.min,
                ensure_utc(pair[0].last_watched_at) or _MIN_UTC_DT,
                pair[0].id,
            ),
            reverse=True,
        )
    else:
        active_pairs.sort(
            key=lambda pair: (
                ensure_utc(pair[0].last_watched_at) or _MIN_UTC_DT,
                pair[1].air_date or date.min,
                pair[0].id,
            ),
            reverse=True,
        )

    total = len(active_pairs)
    offset = (page - 1) * limit
    paged_rows = [prog for prog, _ in active_pairs[offset : offset + limit]]
    items = await _hydrate_my_show_items(db, user.id, paged_rows, next_ep_map=next_ep_map)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/shows/{show_id}/next-episode", response_model=EpisodeOut | None)
async def get_next_episode(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EpisodeOut | None:
    show_exists = (
        await db.execute(select(Show.id).where(Show.id == show_id))
    ).scalar_one_or_none()
    if show_exists is None:
        raise HTTPException(status_code=404, detail="Show not found")

    next_map = await get_next_episodes_for_shows(db, user.id, [show_id])
    ep = next_map.get(show_id)
    return EpisodeOut.model_validate(ep) if ep is not None else None


@router.get("/my-shows", response_model=PaginatedOut[MyShowItemOut])
async def get_my_shows(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    status_filter: str | None = Query(
        default=None, alias="status", pattern=r"^(watching|completed|plan_to_watch|hidden)$"
    ),
    include_hidden: bool = Query(default=False),
    q: str | None = Query(default=None, max_length=120),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[MyShowItemOut]:
    stmt = (
        select(UserShowProgress)
        .options(selectinload(UserShowProgress.show))
        .where(UserShowProgress.user_id == user.id)
    )
    count_stmt = select(func.count(UserShowProgress.id)).where(
        UserShowProgress.user_id == user.id
    )
    if status_filter == "hidden":
        stmt = stmt.where(UserShowProgress.hidden.is_(True))
        count_stmt = count_stmt.where(UserShowProgress.hidden.is_(True))
    else:
        if status_filter:
            stmt = stmt.where(UserShowProgress.status == status_filter)
            count_stmt = count_stmt.where(UserShowProgress.status == status_filter)
        if not include_hidden:
            stmt = stmt.where(UserShowProgress.hidden.is_(False))
            count_stmt = count_stmt.where(UserShowProgress.hidden.is_(False))
    if q and q.strip():
        like_q = f"%{q.strip()}%"
        stmt = stmt.join(Show, UserShowProgress.show_id == Show.id).where(
            Show.name.ilike(like_q)
        )
        count_stmt = count_stmt.join(Show, UserShowProgress.show_id == Show.id).where(
            Show.name.ilike(like_q)
        )

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    offset = (page - 1) * limit
    if total == 0 or offset >= total:
        return build_paginated([], total=total, page=page, limit=limit)

    rows = list(
        (
            await db.execute(
                stmt.order_by(
                    UserShowProgress.last_watched_at.desc().nulls_last(),
                    UserShowProgress.id.desc(),
                )
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = await _hydrate_my_show_items(db, user.id, rows)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/watchlist", response_model=PaginatedOut[WatchlistItemOut])
async def list_watchlist(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    item_type: str | None = Query(
        default=None, pattern=r"^(movie|show|season|episode)$"
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[WatchlistItemOut]:
    stmt = (
        select(WatchlistItem)
        .options(selectinload(WatchlistItem.movie), selectinload(WatchlistItem.show))
        .where(WatchlistItem.user_id == user.id)
    )
    count_stmt = select(func.count(WatchlistItem.id)).where(
        WatchlistItem.user_id == user.id
    )
    if item_type:
        stmt = stmt.where(WatchlistItem.item_type == item_type)
        count_stmt = count_stmt.where(WatchlistItem.item_type == item_type)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    offset = (page - 1) * limit
    if total == 0 or offset >= total:
        return build_paginated([], total=total, page=page, limit=limit)

    rows = list(
        (
            await db.execute(
                stmt.order_by(WatchlistItem.rank, WatchlistItem.listed_at.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = [
        WatchlistItemOut(
            id=item.id,
            item_type=item.item_type,
            rank=item.rank,
            listed_at=item.listed_at,
            notes=item.notes,
            movie=MovieOut.model_validate(item.movie) if item.movie else None,
            show=ShowOut.model_validate(item.show) if item.show else None,
        )
        for item in rows
    ]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.post("/watchlist", response_model=WatchlistItemOut, status_code=status.HTTP_201_CREATED)
async def add_watchlist(
    body: WatchlistAddIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> WatchlistItemOut:
    fk_col = {
        "movie": WatchlistItem.movie_id,
        "show": WatchlistItem.show_id,
        "season": WatchlistItem.season_id,
        "episode": WatchlistItem.episode_id,
    }[body.item_type]

    existing = await db.execute(
        select(WatchlistItem).where(
            WatchlistItem.user_id == user.id,
            WatchlistItem.item_type == body.item_type,
            fk_col == body.item_id,
        )
    )
    item = existing.scalar_one_or_none()
    if item is None:
        max_rank_res = await db.execute(
            select(func.coalesce(func.max(WatchlistItem.rank), 0)).where(
                WatchlistItem.user_id == user.id
            )
        )
        next_rank = int(max_rank_res.scalar_one() or 0) + 1
        kwargs = {f"{body.item_type}_id": body.item_id}
        item = WatchlistItem(
            user_id=user.id,
            item_type=body.item_type,
            rank=next_rank,
            notes=body.notes,
            **kwargs,
        )
        db.add(item)
        field = {
            "movie": "movies_watchlisted_at",
            "show": "shows_watchlisted_at",
            "season": "seasons_watchlisted_at",
            "episode": "episodes_watchlisted_at",
        }[body.item_type]
        await touch_activity(db, user.id, field)
        await db.commit()
    res = await db.execute(
        select(WatchlistItem)
        .options(selectinload(WatchlistItem.movie), selectinload(WatchlistItem.show))
        .where(WatchlistItem.id == item.id)
    )
    loaded = res.scalar_one()
    return WatchlistItemOut(
        id=loaded.id,
        item_type=loaded.item_type,
        rank=loaded.rank,
        listed_at=loaded.listed_at,
        notes=loaded.notes,
        movie=MovieOut.model_validate(loaded.movie) if loaded.movie else None,
        show=ShowOut.model_validate(loaded.show) if loaded.show else None,
    )


@router.delete("/watchlist/{watchlist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_watchlist(
    watchlist_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    res = await db.execute(
        delete(WatchlistItem).where(
            WatchlistItem.id == watchlist_id, WatchlistItem.user_id == user.id
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    await db.commit()


@router.get("/ratings", response_model=PaginatedOut[RatingOut])
async def list_ratings(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[RatingOut]:
    total = int(
        (
            await db.execute(
                select(func.count(Rating.id)).where(Rating.user_id == user.id)
            )
        ).scalar_one()
        or 0
    )
    offset = (page - 1) * limit
    if total == 0 or offset >= total:
        return build_paginated([], total=total, page=page, limit=limit)

    res = await db.execute(
        select(Rating)
        .where(Rating.user_id == user.id)
        .order_by(Rating.rated_at.desc())
        .offset(offset)
        .limit(limit)
    )
    items = [
        RatingOut(
            id=r.id,
            item_type=r.item_type,
            rating=r.rating,
            rated_at=r.rated_at,
            movie_id=r.movie_id,
            show_id=r.show_id,
            season_id=r.season_id,
            episode_id=r.episode_id,
        )
        for r in res.scalars().all()
    ]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.post("/ratings", response_model=RatingOut)
async def upsert_rating(
    body: RatingIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RatingOut:
    fk_col = {
        "movie": Rating.movie_id,
        "show": Rating.show_id,
        "season": Rating.season_id,
        "episode": Rating.episode_id,
    }[body.item_type]

    res = await db.execute(
        select(Rating)
        .where(
            Rating.user_id == user.id,
            Rating.item_type == body.item_type,
            fk_col == body.item_id,
        )
        .order_by(Rating.rated_at.desc())
    )
    existing_rows = list(res.scalars().all())
    rating_obj = existing_rows[0] if existing_rows else None
    if rating_obj is None:
        kwargs = {f"{body.item_type}_id": body.item_id}
        rating_obj = Rating(
            user_id=user.id,
            item_type=body.item_type,
            rating=body.rating,
            **kwargs,
        )
        db.add(rating_obj)
    else:
        rating_obj.rating = body.rating
        rating_obj.rated_at = utcnow()
        for dup in existing_rows[1:]:
            await db.delete(dup)

    field = {
        "movie": "movies_rated_at",
        "show": "shows_rated_at",
        "season": "seasons_rated_at",
        "episode": "episodes_rated_at",
    }[body.item_type]
    await touch_activity(db, user.id, field)
    await db.commit()
    await db.refresh(rating_obj)
    return RatingOut(
        id=rating_obj.id,
        item_type=rating_obj.item_type,
        rating=rating_obj.rating,
        rated_at=rating_obj.rated_at,
        movie_id=rating_obj.movie_id,
        show_id=rating_obj.show_id,
        season_id=rating_obj.season_id,
        episode_id=rating_obj.episode_id,
    )


@router.delete("/ratings", status_code=status.HTTP_200_OK)
async def delete_rating(
    item_type: str = Query(pattern=r"^(movie|show|season|episode)$"),
    item_id: int = Query(ge=1),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    fk_col = {
        "movie": Rating.movie_id,
        "show": Rating.show_id,
        "season": Rating.season_id,
        "episode": Rating.episode_id,
    }[item_type]
    res = await db.execute(
        delete(Rating).where(
            Rating.user_id == user.id,
            Rating.item_type == item_type,
            fk_col == item_id,
        )
    )
    removed = res.rowcount or 0
    if removed:
        field = {
            "movie": "movies_rated_at",
            "show": "shows_rated_at",
            "season": "seasons_rated_at",
            "episode": "episodes_rated_at",
        }[item_type]
        await touch_activity(db, user.id, field)
        await db.commit()
    return {"removed": removed}


@router.get("/movies/{movie_id}/status")
async def movie_user_status(
    movie_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | bool | None]:
    row = (
        await db.execute(
            select(
                select(func.count(WatchHistory.id))
                .where(
                    WatchHistory.user_id == user.id,
                    WatchHistory.item_type == "movie",
                    WatchHistory.movie_id == movie_id,
                )
                .scalar_subquery()
                .label("plays"),
                select(WatchlistItem.id)
                .where(
                    WatchlistItem.user_id == user.id,
                    WatchlistItem.item_type == "movie",
                    WatchlistItem.movie_id == movie_id,
                )
                .limit(1)
                .scalar_subquery()
                .label("watchlist_id"),
                select(Rating.rating)
                .where(
                    Rating.user_id == user.id,
                    Rating.item_type == "movie",
                    Rating.movie_id == movie_id,
                )
                .order_by(Rating.rated_at.desc())
                .limit(1)
                .scalar_subquery()
                .label("rating_val"),
            )
        )
    ).one()
    plays = int(row.plays or 0)
    return {
        "watched": plays > 0,
        "plays": plays,
        "watchlist_id": row.watchlist_id,
        "rating": row.rating_val,
    }


def _to_history_item_out(row: WatchHistory) -> WatchHistoryItemOut:
    ep = row.episode
    show = ep.show if ep is not None else None
    return WatchHistoryItemOut(
        id=row.id,
        item_type=row.item_type,
        watched_at=ensure_utc(row.watched_at) or row.watched_at,
        action=row.action,
        movie=MovieOut.model_validate(row.movie) if row.movie is not None else None,
        show=ShowOut.model_validate(show) if show is not None else None,
        episode=EpisodeOut.model_validate(ep) if ep is not None else None,
    )


@router.get("/history", response_model=PaginatedOut[WatchHistoryItemOut])
async def list_watch_history(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    item_type: str | None = Query(default=None, pattern=r"^(movie|episode)$"),
    q: str | None = Query(default=None, max_length=120),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[WatchHistoryItemOut]:
    """Return chronological watch history plays with optional type/title filter."""
    stmt = (
        select(WatchHistory)
        .options(
            selectinload(WatchHistory.movie),
            selectinload(WatchHistory.episode).selectinload(Episode.show),
        )
        .where(WatchHistory.user_id == user.id)
    )
    count_stmt = select(func.count(WatchHistory.id)).where(WatchHistory.user_id == user.id)

    if item_type:
        stmt = stmt.where(WatchHistory.item_type == item_type)
        count_stmt = count_stmt.where(WatchHistory.item_type == item_type)

    if q and q.strip():
        like_q = f"%{q.strip()}%"
        search_pred = or_(
            Movie.title.ilike(like_q),
            Show.name.ilike(like_q),
            Episode.name.ilike(like_q),
        )
        stmt = (
            stmt.outerjoin(Movie, WatchHistory.movie_id == Movie.id)
            .outerjoin(Episode, WatchHistory.episode_id == Episode.id)
            .outerjoin(Show, Episode.show_id == Show.id)
            .where(search_pred)
        )
        count_stmt = (
            count_stmt.outerjoin(Movie, WatchHistory.movie_id == Movie.id)
            .outerjoin(Episode, WatchHistory.episode_id == Episode.id)
            .outerjoin(Show, Episode.show_id == Show.id)
            .where(search_pred)
        )

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    offset = (page - 1) * limit
    if total == 0 or offset >= total:
        return build_paginated([], total=total, page=page, limit=limit)

    rows = list(
        (
            await db.execute(
                stmt.order_by(WatchHistory.watched_at.desc(), WatchHistory.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return build_paginated(
        [_to_history_item_out(r) for r in rows], total=total, page=page, limit=limit
    )


@router.patch("/history/{history_id}", response_model=WatchHistoryItemOut)
async def update_watch_history_entry(
    history_id: int,
    body: HistoryEntryUpdateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> WatchHistoryItemOut:
    """Update the watched_at timestamp (backdate or edit) of a specific watch play."""
    row = (
        await db.execute(
            select(WatchHistory)
            .options(
                selectinload(WatchHistory.movie),
                selectinload(WatchHistory.episode).selectinload(Episode.show),
            )
            .where(WatchHistory.id == history_id, WatchHistory.user_id == user.id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="History entry not found")

    row.watched_at = resolve_watched_at(body.watched_at)
    if row.item_type == "episode" and row.episode is not None:
        await HistoryService(db, user.id).recompute_show_progress(row.episode.show_id)
        await touch_activity(db, user.id, "episodes_watched_at")
    else:
        await touch_activity(db, user.id, "movies_watched_at")

    await db.commit()
    return _to_history_item_out(row)


@router.delete("/history/{history_id}", status_code=status.HTTP_200_OK)
async def delete_watch_history_entry(
    history_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    """Remove a single watch play by history ID and recompute show progress if needed."""
    movies_del, eps_del = await HistoryService(db, user.id).remove_history_by_ids([history_id])
    removed = movies_del + eps_del
    if removed == 0:
        raise HTTPException(status_code=404, detail="History entry not found")
    await db.commit()
    return {"removed": removed}
