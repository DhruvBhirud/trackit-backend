from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.deps import trakt_headers
from app.compat.ids import (
    episode_to_trakt,
    movie_to_trakt,
    resolve_episode,
    resolve_movie,
    resolve_show,
    show_to_trakt,
)
from app.compat.pagination import PaginationParams, set_pagination_headers
from app.compat.schemas import TraktIds
from app.database import get_db
from app.deps import get_tmdb_client
from app.models import Movie, Show
from app.services.tmdb_client import TMDBClient, TMDBError

router = APIRouter(
    prefix="/search",
    tags=["compat-search"],
    dependencies=[Depends(trakt_headers)],
)


@router.get("/{id_type}/{item_id}")
async def search_by_id(
    id_type: str,
    item_id: str,
    response: Response,
    type: str | None = Query(default=None),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    if id_type not in ("trakt", "imdb", "tmdb", "tvdb"):
        raise HTTPException(status_code=400, detail="Unsupported id_type")

    ids_kwargs: dict[str, Any] = {}
    if id_type == "imdb":
        ids_kwargs["imdb"] = item_id
    else:
        if not item_id.isdigit():
            raise HTTPException(status_code=400, detail="Numeric ID required")
        ids_kwargs[id_type] = int(item_id)

    ids = TraktIds(**ids_kwargs)
    requested_types = (
        [t.strip() for t in type.split(",") if t.strip()]
        if type
        else ["movie", "show", "episode"]
    )
    results: list[dict[str, Any]] = []

    if "movie" in requested_types:
        movie = await resolve_movie(db, ids, tmdb=tmdb)
        if movie is not None:
            results.append(
                {
                    "type": "movie",
                    "score": 1000.0,
                    "movie": movie_to_trakt(movie, extended=extended),
                }
            )
    if "show" in requested_types:
        show = await resolve_show(db, ids, tmdb=tmdb)
        if show is not None:
            results.append(
                {
                    "type": "show",
                    "score": 1000.0,
                    "show": show_to_trakt(show, extended=extended),
                }
            )
    if "episode" in requested_types:
        ep = await resolve_episode(db, ids, tmdb=tmdb)
        if ep is not None:
            show_res = await db.execute(select(Show).where(Show.id == ep.show_id))
            parent_show = show_res.scalar_one_or_none()
            results.append(
                {
                    "type": "episode",
                    "score": 1000.0,
                    "episode": episode_to_trakt(ep, extended=extended),
                    "show": show_to_trakt(parent_show, extended=extended)
                    if parent_show
                    else None,
                }
            )

    total = len(results)
    paged = results[pagination.offset : pagination.offset + pagination.limit]
    set_pagination_headers(response, pagination.page, pagination.limit, total)
    return paged


@router.get("/{search_type}")
async def search_text(
    search_type: str,
    response: Response,
    query: str = Query(min_length=1),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    types = [t.strip() for t in search_type.split(",") if t.strip()]
    valid = {"movie", "show"}
    if not types or not all(t in valid for t in types):
        raise HTTPException(status_code=400, detail="Unsupported search type")

    results: list[dict[str, Any]] = []
    if tmdb.is_configured:
        try:
            if "movie" in types:
                data = await tmdb.search_movies(query, page=pagination.page)
                for r in data.get("results", []):
                    date_str = r.get("release_date") or ""
                    year = int(date_str[:4]) if len(date_str) >= 4 else None
                    results.append(
                        {
                            "type": "movie",
                            "score": float(r.get("popularity") or 10.0),
                            "movie": {
                                "title": r.get("title") or "",
                                "year": year,
                                "ids": {"tmdb": int(r["id"])},
                            },
                        }
                    )
            if "show" in types:
                data = await tmdb.search_shows(query, page=pagination.page)
                for r in data.get("results", []):
                    date_str = r.get("first_air_date") or ""
                    year = int(date_str[:4]) if len(date_str) >= 4 else None
                    results.append(
                        {
                            "type": "show",
                            "score": float(r.get("popularity") or 10.0),
                            "show": {
                                "title": r.get("name") or "",
                                "year": year,
                                "ids": {"tmdb": int(r["id"])},
                            },
                        }
                    )
        except TMDBError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    else:
        like_q = f"%{query}%"
        if "movie" in types:
            m_res = await db.execute(select(Movie).where(Movie.title.ilike(like_q)))
            for m in m_res.scalars().all():
                results.append(
                    {
                        "type": "movie",
                        "score": 100.0,
                        "movie": movie_to_trakt(m, extended=extended),
                    }
                )
        if "show" in types:
            s_res = await db.execute(select(Show).where(Show.name.ilike(like_q)))
            for s in s_res.scalars().all():
                results.append(
                    {
                        "type": "show",
                        "score": 100.0,
                        "show": show_to_trakt(s, extended=extended),
                    }
                )

    total = len(results)
    paged = results[pagination.offset : pagination.offset + pagination.limit]
    set_pagination_headers(response, pagination.page, pagination.limit, total)
    return paged
