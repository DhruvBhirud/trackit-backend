from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select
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
    MovieOut,
    MyMovieItemOut,
    MyShowItemOut,
    RatingIn,
    RatingOut,
    ShowOut,
    ShowProgressOut,
    WatchEpisodeIn,
    WatchlistAddIn,
    WatchlistItemOut,
    WatchMovieIn,
)
from app.services.tracking_service import HistoryService, touch_activity

router = APIRouter(prefix="/api/v1/tracking", tags=["tracking"])


@router.post("/episodes/{episode_id}/watch")
async def watch_episode(
    episode_id: int,
    body: WatchEpisodeIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    res = await db.execute(select(Episode).where(Episode.id == episode_id))
    episode = res.scalar_one_or_none()
    if episode is None:
        raise HTTPException(status_code=404, detail="Episode not found")

    svc = HistoryService(db, user.id)
    entry = await svc.add_episode(episode, body.watched_at if body else None)
    prog_res = await db.execute(
        select(UserShowProgress).where(
            UserShowProgress.user_id == user.id,
            UserShowProgress.show_id == episode.show_id,
        )
    )
    progress = prog_res.scalar_one()
    await db.commit()
    return {
        "history_id": entry.id,
        "episode_id": episode.id,
        "show_id": episode.show_id,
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
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float | str]:
    res = await db.execute(
        select(Season).options(selectinload(Season.episodes)).where(Season.id == season_id)
    )
    season = res.scalar_one_or_none()
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found")

    svc = HistoryService(db, user.id)
    added = 0
    for ep in sorted(season.episodes, key=lambda e: e.episode_number):
        await svc.add_episode(ep, recompute=False)
        added += 1
    progress = await svc.recompute_show_progress(season.show_id)
    await db.commit()
    return {
        "added": added,
        "show_id": season.show_id,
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


@router.get("/my-movies", response_model=list[MyMovieItemOut])
async def get_my_movies(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[MyMovieItemOut]:
    res = await db.execute(
        select(
            WatchHistory.movie_id,
            func.count(WatchHistory.id).label("plays"),
            func.max(WatchHistory.watched_at).label("last_watched_at"),
        )
        .where(
            WatchHistory.user_id == user.id,
            WatchHistory.item_type == "movie",
            WatchHistory.movie_id.is_not(None),
        )
        .group_by(WatchHistory.movie_id)
        .order_by(func.max(WatchHistory.watched_at).desc())
    )
    rows = res.all()
    movie_ids = [r.movie_id for r in rows if r.movie_id is not None]
    if not movie_ids:
        return []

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

    out: list[MyMovieItemOut] = []
    for row in rows:
        movie = movies_by_id.get(row.movie_id)
        if movie is None:
            continue
        out.append(
            MyMovieItemOut(
                movie=MovieOut.model_validate(movie),
                plays=int(row.plays),
                last_watched_at=row.last_watched_at,
                rating=ratings_by_id.get(movie.id),
            )
        )
    return out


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

    return ShowProgressOut(
        show_id=show.id,
        episodes_watched=completed,
        aired_episodes=aired,
        total_episodes=show.total_episodes,
        progress_percent=pct,
        status=prog_status,
        last_watched_at=detail["last_watched_at"],
        next_episode=(
            EpisodeOut.model_validate(detail["next_episode"])
            if detail["next_episode"] is not None
            else None
        ),
    )


@router.get("/shows/{show_id}/next-episode", response_model=EpisodeOut | None)
async def get_next_episode(
    show_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EpisodeOut | None:
    res = await db.execute(select(Show).where(Show.id == show_id))
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    svc = HistoryService(db, user.id)
    detail = await svc.get_show_progress_detail(show)
    ep = detail["next_episode"]
    return EpisodeOut.model_validate(ep) if ep is not None else None


@router.get("/my-shows", response_model=list[MyShowItemOut])
async def get_my_shows(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[MyShowItemOut]:
    res = await db.execute(
        select(UserShowProgress)
        .options(selectinload(UserShowProgress.show))
        .where(UserShowProgress.user_id == user.id)
        .order_by(UserShowProgress.last_watched_at.desc().nulls_last())
    )
    svc = HistoryService(db, user.id)
    out: list[MyShowItemOut] = []
    for prog in res.scalars().all():
        if prog.show is None:
            continue
        detail = await svc.get_show_progress_detail(prog.show)
        aired = detail["aired"]
        completed = detail["completed"]
        pct = round(min(100.0, (completed / aired) * 100.0), 2) if aired > 0 else 0.0
        out.append(
            MyShowItemOut(
                show=ShowOut.model_validate(prog.show),
                progress=ShowProgressOut(
                    show_id=prog.show.id,
                    episodes_watched=completed,
                    aired_episodes=aired,
                    total_episodes=prog.show.total_episodes,
                    progress_percent=pct,
                    status=prog.status,
                    last_watched_at=detail["last_watched_at"],
                    next_episode=(
                        EpisodeOut.model_validate(detail["next_episode"])
                        if detail["next_episode"] is not None
                        else None
                    ),
                ),
            )
        )
    return out


@router.get("/watchlist", response_model=list[WatchlistItemOut])
async def list_watchlist(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[WatchlistItemOut]:
    res = await db.execute(
        select(WatchlistItem)
        .options(selectinload(WatchlistItem.movie), selectinload(WatchlistItem.show))
        .where(WatchlistItem.user_id == user.id)
        .order_by(WatchlistItem.rank, WatchlistItem.listed_at.desc())
    )
    items = list(res.scalars().all())
    return [
        WatchlistItemOut(
            id=item.id,
            item_type=item.item_type,
            rank=item.rank,
            listed_at=item.listed_at,
            notes=item.notes,
            movie=MovieOut.model_validate(item.movie) if item.movie else None,
            show=ShowOut.model_validate(item.show) if item.show else None,
        )
        for item in items
    ]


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


@router.get("/ratings", response_model=list[RatingOut])
async def list_ratings(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[RatingOut]:
    res = await db.execute(
        select(Rating)
        .where(Rating.user_id == user.id)
        .order_by(Rating.rated_at.desc())
    )
    return [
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
        select(Rating).where(
            Rating.user_id == user.id,
            Rating.item_type == body.item_type,
            fk_col == body.item_id,
        )
    )
    rating_obj = res.scalar_one_or_none()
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


@router.get("/movies/{movie_id}/status")
async def movie_user_status(
    movie_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | bool | None]:
    plays_res = await db.execute(
        select(func.count(WatchHistory.id)).where(
            WatchHistory.user_id == user.id,
            WatchHistory.item_type == "movie",
            WatchHistory.movie_id == movie_id,
        )
    )
    plays = int(plays_res.scalar_one() or 0)
    wl_res = await db.execute(
        select(WatchlistItem.id).where(
            WatchlistItem.user_id == user.id,
            WatchlistItem.item_type == "movie",
            WatchlistItem.movie_id == movie_id,
        )
    )
    wl_id = wl_res.scalar_one_or_none()
    r_res = await db.execute(
        select(Rating.rating).where(
            Rating.user_id == user.id,
            Rating.item_type == "movie",
            Rating.movie_id == movie_id,
        )
    )
    rating_val = r_res.scalar_one_or_none()
    return {
        "watched": plays > 0,
        "plays": plays,
        "watchlist_id": wl_id,
        "rating": rating_val,
    }
