from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user, get_tmdb_client
from app.models import Movie, Season, Show, User
from app.schemas import MovieOut, SearchResultItem, ShowDetailOut
from app.services.catalog_service import get_or_import_movie, get_or_import_show
from app.services.tmdb_client import TMDBClient, TMDBError, TMDBNotConfiguredError

router = APIRouter(prefix="/api/v1/catalog", tags=["catalog"])


@router.get("/search", response_model=list[SearchResultItem])
async def search_catalog(
    q: str = Query(min_length=1, max_length=120),
    media_type: str = Query(default="multi", pattern=r"^(multi|movie|tv)$"),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[SearchResultItem]:
    items: list[SearchResultItem] = []
    if tmdb.is_configured:
        try:
            if media_type == "movie":
                data = await tmdb.search_movies(q)
                raw_results = [{**r, "media_type": "movie"} for r in data.get("results", [])]
            elif media_type == "tv":
                data = await tmdb.search_shows(q)
                raw_results = [{**r, "media_type": "tv"} for r in data.get("results", [])]
            else:
                data = await tmdb.search_multi(q)
                raw_results = [
                    r for r in data.get("results", []) if r.get("media_type") in ("movie", "tv")
                ]
        except TMDBNotConfiguredError:
            raw_results = []
        except TMDBError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        movie_tmdbs = [int(r["id"]) for r in raw_results if r.get("media_type") == "movie"]
        show_tmdbs = [int(r["id"]) for r in raw_results if r.get("media_type") == "tv"]

        local_movies: dict[int, int] = {}
        if movie_tmdbs:
            m_res = await db.execute(
                select(Movie.tmdb_id, Movie.id).where(Movie.tmdb_id.in_(movie_tmdbs))
            )
            local_movies = {row.tmdb_id: row.id for row in m_res.all()}

        local_shows: dict[int, int] = {}
        if show_tmdbs:
            s_res = await db.execute(
                select(Show.tmdb_id, Show.id).where(Show.tmdb_id.in_(show_tmdbs))
            )
            local_shows = {row.tmdb_id: row.id for row in s_res.all()}

        for r in raw_results:
            mtype = r["media_type"]
            tid = int(r["id"])
            title = r.get("title") or r.get("name") or ""
            date_str = r.get("release_date") or r.get("first_air_date") or ""
            year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
            local_id = local_movies.get(tid) if mtype == "movie" else local_shows.get(tid)
            items.append(
                SearchResultItem(
                    media_type=mtype,
                    tmdb_id=tid,
                    title=title,
                    year=year,
                    overview=r.get("overview") or "",
                    poster_path=r.get("poster_path") or "",
                    local_id=local_id,
                )
            )
        return items

    # Fallback local DB search when TMDB_API_KEY is not configured
    like_q = f"%{q}%"
    if media_type in ("multi", "movie"):
        m_res = await db.execute(select(Movie).where(Movie.title.ilike(like_q)).limit(20))
        for m in m_res.scalars().all():
            items.append(
                SearchResultItem(
                    media_type="movie",
                    tmdb_id=m.tmdb_id,
                    title=m.title,
                    year=m.year,
                    overview=m.overview,
                    poster_path=m.poster_path,
                    local_id=m.id,
                )
            )
    if media_type in ("multi", "tv"):
        s_res = await db.execute(select(Show).where(Show.name.ilike(like_q)).limit(20))
        for s in s_res.scalars().all():
            items.append(
                SearchResultItem(
                    media_type="tv",
                    tmdb_id=s.tmdb_id,
                    title=s.name,
                    year=s.year,
                    overview=s.overview,
                    poster_path=s.poster_path,
                    local_id=s.id,
                )
            )
    return items


async def _discover_for_type(
    db: AsyncSession, tmdb: TMDBClient, media_type: str, category: str
) -> list[SearchResultItem]:
    raw_results: list[dict] = []
    if tmdb.is_configured:
        try:
            data = (
                await tmdb.trending(media_type)
                if category == "trending"
                else await tmdb.popular(media_type)
            )
            raw_results = data.get("results", [])[:20]
        except TMDBNotConfiguredError:
            raw_results = []
        except TMDBError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    if raw_results:
        tmdbs = [int(r["id"]) for r in raw_results if r.get("id") is not None]
        local_map: dict[int, int] = {}
        if tmdbs:
            if media_type == "movie":
                res = await db.execute(
                    select(Movie.tmdb_id, Movie.id).where(Movie.tmdb_id.in_(tmdbs))
                )
            else:
                res = await db.execute(
                    select(Show.tmdb_id, Show.id).where(Show.tmdb_id.in_(tmdbs))
                )
            local_map = {row.tmdb_id: row.id for row in res.all()}

        out: list[SearchResultItem] = []
        for r in raw_results:
            tid = int(r["id"])
            title = r.get("title") or r.get("name") or ""
            date_str = r.get("release_date") or r.get("first_air_date") or ""
            year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
            out.append(
                SearchResultItem(
                    media_type=media_type,
                    tmdb_id=tid,
                    title=title,
                    year=year,
                    overview=r.get("overview") or "",
                    poster_path=r.get("poster_path") or "",
                    local_id=local_map.get(tid),
                )
            )
        return out

    if media_type == "movie":
        m_res = await db.execute(
            select(Movie).order_by(Movie.last_synced_at.desc()).limit(20)
        )
        return [
            SearchResultItem(
                media_type="movie",
                tmdb_id=m.tmdb_id,
                title=m.title,
                year=m.year,
                overview=m.overview,
                poster_path=m.poster_path,
                local_id=m.id,
            )
            for m in m_res.scalars().all()
        ]
    s_res = await db.execute(select(Show).order_by(Show.last_synced_at.desc()).limit(20))
    return [
        SearchResultItem(
            media_type="tv",
            tmdb_id=s.tmdb_id,
            title=s.name,
            year=s.year,
            overview=s.overview,
            poster_path=s.poster_path,
            local_id=s.id,
        )
        for s in s_res.scalars().all()
    ]


@router.get("/discover", response_model=list[SearchResultItem])
async def discover_catalog(
    media_type: str = Query(default="all", pattern=r"^(all|movie|tv)$"),
    category: str = Query(default="trending", pattern=r"^(trending|popular)$"),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[SearchResultItem]:
    if media_type == "all":
        movies = await _discover_for_type(db, tmdb, "movie", category)
        shows = await _discover_for_type(db, tmdb, "tv", category)
        combined: list[SearchResultItem] = []
        for idx in range(max(len(movies), len(shows))):
            if idx < len(shows):
                combined.append(shows[idx])
            if idx < len(movies):
                combined.append(movies[idx])
        return combined[:24]
    return await _discover_for_type(db, tmdb, media_type, category)


@router.post("/movies/{tmdb_id}/import", response_model=MovieOut)
async def import_movie(
    tmdb_id: int,
    _: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> MovieOut:
    try:
        movie = await get_or_import_movie(db, tmdb_id, tmdb_client=tmdb)
    except TMDBNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TMDBError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return MovieOut.model_validate(movie)


@router.post("/shows/{tmdb_id}/import", response_model=ShowDetailOut)
async def import_show(
    tmdb_id: int,
    _: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> ShowDetailOut:
    try:
        show = await get_or_import_show(db, tmdb_id, tmdb_client=tmdb)
    except TMDBNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TMDBError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ShowDetailOut.model_validate(show)


@router.get("/movies/{movie_id}", response_model=MovieOut)
async def get_movie(movie_id: int, db: AsyncSession = Depends(get_db)) -> MovieOut:
    res = await db.execute(select(Movie).where(Movie.id == movie_id))
    movie = res.scalar_one_or_none()
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")
    return MovieOut.model_validate(movie)


@router.get("/shows/{show_id}", response_model=ShowDetailOut)
async def get_show(show_id: int, db: AsyncSession = Depends(get_db)) -> ShowDetailOut:
    res = await db.execute(
        select(Show)
        .options(selectinload(Show.seasons).selectinload(Season.episodes))
        .where(Show.id == show_id)
    )
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    return ShowDetailOut.model_validate(show)
