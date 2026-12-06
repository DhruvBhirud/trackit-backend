from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.deps import trakt_headers
from app.compat.ids import movie_to_trakt, resolve_movie_by_path_id
from app.compat.pagination import PaginationParams, set_pagination_headers
from app.database import get_db
from app.deps import get_tmdb_client
from app.models import Movie, WatchHistory, utcnow
from app.services.tmdb_client import TMDBClient, TMDBError

router = APIRouter(
    prefix="/movies",
    tags=["compat-movies"],
    dependencies=[Depends(trakt_headers)],
)


@router.get("/trending")
async def trending_movies(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    cutoff = utcnow() - timedelta(days=30)
    res = await db.execute(
        select(WatchHistory.movie_id, func.count(WatchHistory.id).label("watchers"))
        .where(WatchHistory.item_type == "movie", WatchHistory.watched_at >= cutoff)
        .group_by(WatchHistory.movie_id)
        .order_by(func.count(WatchHistory.id).desc())
        .limit(pagination.limit)
    )
    rows = res.all()
    if rows:
        m_ids = [r.movie_id for r in rows if r.movie_id is not None]
        m_res = await db.execute(select(Movie).where(Movie.id.in_(m_ids)))
        by_id = {m.id: m for m in m_res.scalars().all()}
        out = [
            {
                "watchers": int(r.watchers),
                "movie": movie_to_trakt(by_id[r.movie_id], extended=extended),
            }
            for r in rows
            if r.movie_id in by_id
        ]
        set_pagination_headers(response, pagination.page, pagination.limit, len(out))
        return out

    if tmdb.is_configured:
        try:
            data = await tmdb.trending("movie", page=pagination.page)
            results = data.get("results", [])
            out = []
            for r in results[: pagination.limit]:
                date_str = r.get("release_date") or ""
                year = int(date_str[:4]) if len(date_str) >= 4 else None
                out.append(
                    {
                        "watchers": int(r.get("popularity") or 1),
                        "movie": {
                            "title": r.get("title") or "",
                            "year": year,
                            "ids": {"tmdb": int(r["id"])},
                        },
                    }
                )
            set_pagination_headers(response, pagination.page, pagination.limit, len(out))
            return out
        except TMDBError:
            pass

    all_movies = (
        await db.execute(
            select(Movie).offset(pagination.offset).limit(pagination.limit)
        )
    ).scalars().all()
    out = [{"watchers": 1, "movie": movie_to_trakt(m, extended=extended)} for m in all_movies]
    set_pagination_headers(response, pagination.page, pagination.limit, len(out))
    return out


@router.get("/popular")
async def popular_movies(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    if tmdb.is_configured:
        try:
            data = await tmdb.popular("movie", page=pagination.page)
            out = []
            for r in data.get("results", [])[: pagination.limit]:
                date_str = r.get("release_date") or ""
                year = int(date_str[:4]) if len(date_str) >= 4 else None
                out.append(
                    {
                        "title": r.get("title") or "",
                        "year": year,
                        "ids": {"tmdb": int(r["id"])},
                    }
                )
            set_pagination_headers(response, pagination.page, pagination.limit, len(out))
            return out
        except TMDBError:
            pass

    all_movies = (
        await db.execute(select(Movie).offset(pagination.offset).limit(pagination.limit))
    ).scalars().all()
    out = [movie_to_trakt(m, extended=extended) for m in all_movies]
    set_pagination_headers(response, pagination.page, pagination.limit, len(out))
    return out


@router.get("/{movie_id}")
async def get_movie(
    movie_id: str,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    movie = await resolve_movie_by_path_id(db, movie_id, tmdb=tmdb)
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")
    return movie_to_trakt(movie, extended=extended)
