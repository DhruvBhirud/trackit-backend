import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user, get_optional_user, get_tmdb_client
from app.models import Movie, Season, Show, User, UserShowProgress, WatchHistory, WatchlistItem
from app.schemas import (
    CastMemberOut,
    CatalogGenresOut,
    ContentSuitabilityOut,
    CrewMemberOut,
    MovieDetailOut,
    MovieOut,
    PaginatedOut,
    SearchResultItem,
    ShowDetailOut,
    TrailerVideoOut,
    WatchProviderItemOut,
    WatchProvidersOut,
    build_paginated,
)
from app.services.catalog_search import (
    _THEME_EXPANSIONS,
    SmartSearchIntent,
    build_discover_params,
    get_genre_catalog,
    parse_smart_search_query,
    resolve_genre_for_media,
    resolve_keyword_ids,
)
from app.services.catalog_service import get_or_import_movie, get_or_import_show, parse_date
from app.services.suitability_service import build_content_suitability, fetch_dtdd_warnings
from app.services.tmdb_client import TMDBClient, TMDBError, TMDBNotConfiguredError

router = APIRouter(prefix="/api/v1/catalog", tags=["catalog"])


async def _attach_watchlist_ids(
    db: AsyncSession, viewer: User | None, items: list[SearchResultItem]
) -> list[SearchResultItem]:
    if viewer is None or not items:
        return items
    movie_ids = [it.local_id for it in items if it.media_type == "movie" and it.local_id]
    show_ids = [it.local_id for it in items if it.media_type == "tv" and it.local_id]
    if not movie_ids and not show_ids:
        return items

    conditions = []
    if movie_ids:
        conditions.append(
            and_(WatchlistItem.item_type == "movie", WatchlistItem.movie_id.in_(movie_ids))
        )
    if show_ids:
        conditions.append(
            and_(WatchlistItem.item_type == "show", WatchlistItem.show_id.in_(show_ids))
        )

    wl_rows = (
        await db.execute(
            select(
                WatchlistItem.item_type,
                WatchlistItem.movie_id,
                WatchlistItem.show_id,
                WatchlistItem.id,
            ).where(WatchlistItem.user_id == viewer.id, or_(*conditions))
        )
    ).all()
    wl_movies = {
        r.movie_id: r.id for r in wl_rows if r.item_type == "movie" and r.movie_id is not None
    }
    wl_shows = {
        r.show_id: r.id for r in wl_rows if r.item_type == "show" and r.show_id is not None
    }

    movie_plays: dict[int, int] = {}
    if movie_ids:
        hist_rows = (
            await db.execute(
                select(WatchHistory.movie_id, func.count(WatchHistory.id).label("plays"))
                .where(
                    WatchHistory.user_id == viewer.id,
                    WatchHistory.item_type == "movie",
                    WatchHistory.movie_id.in_(movie_ids),
                )
                .group_by(WatchHistory.movie_id)
            )
        ).all()
        movie_plays = {
            r.movie_id: int(r.plays or 0) for r in hist_rows if r.movie_id is not None
        }

    show_progress: dict[int, Any] = {}
    if show_ids:
        prog_rows = (
            await db.execute(
                select(
                    UserShowProgress.show_id,
                    UserShowProgress.episodes_watched,
                    UserShowProgress.aired_episodes,
                    UserShowProgress.progress_percent,
                    UserShowProgress.status,
                ).where(
                    UserShowProgress.user_id == viewer.id,
                    UserShowProgress.show_id.in_(show_ids),
                )
            )
        ).all()
        show_progress = {r.show_id: r for r in prog_rows}

    for it in items:
        if not it.local_id:
            continue
        if it.media_type == "movie":
            it.watchlist_id = wl_movies.get(it.local_id)
            plays = movie_plays.get(it.local_id, 0)
            it.plays = plays
            it.watched = plays > 0
            if plays > 0:
                it.progress_percent = 100.0
                it.watch_status = "completed"
        else:
            it.watchlist_id = wl_shows.get(it.local_id)
            prog = show_progress.get(it.local_id)
            if prog is not None:
                it.episodes_watched = int(prog.episodes_watched or 0)
                it.aired_episodes = int(prog.aired_episodes or 0)
                it.progress_percent = round(float(prog.progress_percent or 0.0), 1)
                it.watch_status = prog.status
                it.watched = (
                    prog.status == "completed" or float(prog.progress_percent or 0.0) >= 100.0
                )
    return items


async def _map_tmdb_results(
    db: AsyncSession,
    raw_results: list[dict[str, Any]],
    forced_media_type: str | None = None,
    viewer: User | None = None,
) -> list[SearchResultItem]:
    if not raw_results:
        return []
    movie_tmdbs = [
        int(r["id"])
        for r in raw_results
        if (forced_media_type or r.get("media_type")) == "movie" and r.get("id") is not None
    ]
    show_tmdbs = [
        int(r["id"])
        for r in raw_results
        if (forced_media_type or r.get("media_type")) == "tv" and r.get("id") is not None
    ]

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

    items: list[SearchResultItem] = []
    for r in raw_results:
        mtype = forced_media_type or r.get("media_type")
        if mtype not in ("movie", "tv") or r.get("id") is None:
            continue
        tid = int(r["id"])
        title = r.get("title") or r.get("name") or ""
        date_str = r.get("release_date") or r.get("first_air_date") or ""
        release_dt = parse_date(date_str)
        year = release_dt.year if release_dt else (
            int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
        )
        local_id = local_movies.get(tid) if mtype == "movie" else local_shows.get(tid)
        items.append(
            SearchResultItem(
                media_type=mtype,
                tmdb_id=tid,
                title=title,
                year=year,
                release_date=release_dt,
                overview=r.get("overview") or "",
                poster_path=r.get("poster_path") or "",
                local_id=local_id,
            )
        )
    return await _attach_watchlist_ids(db, viewer, items)


async def _fetch_tmdb_slice(
    fetcher: Callable[[int], Awaitable[dict[str, Any]]],
    *,
    page: int,
    limit: int,
    filter_multi: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit - 1
    tmdb_start_page = (start_idx // 20) + 1
    tmdb_end_page = (end_idx // 20) + 1

    pages_needed = list(range(tmdb_start_page, tmdb_end_page + 1))
    responses = await asyncio.gather(*(fetcher(p) for p in pages_needed))

    combined: list[dict[str, Any]] = []
    total_results = 0
    for idx, data in enumerate(responses):
        if idx == 0:
            total_results = int(data.get("total_results") or 0)
        page_rows = data.get("results") or []
        if filter_multi:
            page_rows = [r for r in page_rows if r.get("media_type") in ("movie", "tv")]
        combined.extend(page_rows)
        if len(data.get("results") or []) < 20:
            break

    offset_in_window = start_idx - (tmdb_start_page - 1) * 20
    sliced = combined[offset_in_window : offset_in_window + limit]
    if total_results == 0:
        total_results = len(sliced)
    # TMDB caps paginated endpoints at 500 pages (10,000 results)
    return sliced, min(total_results, 10000)


async def _discover_with_fallback(
    tmdb: TMDBClient,
    media_type: str,
    *,
    genre_ids: list[int],
    keyword_ids: list[int],
    has_keyword_filter: bool,
    fallback_genres: list[int],
    origin_country: str | None = None,
    original_language: str | None = None,
    sort: str | None = None,
    upcoming: bool = False,
    parent_safe: bool = False,
    cert_country: str = "US",
    watch_provider_ids: list[int] | None = None,
    watch_region: str | None = None,
    fallback_query: str = "",
    page: int,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch TMDB /discover results, broadening sparse keyword matches on page 1."""
    if not (
        genre_ids
        or keyword_ids
        or origin_country
        or original_language
        or upcoming
        or parent_safe
        or watch_provider_ids
    ):
        if not fallback_query:
            params_base = build_discover_params(media_type, sort=sort, page=1)
            return await _fetch_tmdb_slice(
                lambda p: tmdb.discover(media_type, {**params_base, "page": p}),
                page=page,
                limit=limit,
            )
        fetcher = (
            (lambda p: tmdb.search_movies(fallback_query, page=p))
            if media_type == "movie"
            else (lambda p: tmdb.search_shows(fallback_query, page=p))
        )
        return await _fetch_tmdb_slice(fetcher, page=page, limit=limit)

    params_base = build_discover_params(
        media_type,
        genre_ids=genre_ids,
        keyword_ids=keyword_ids,
        origin_country=origin_country,
        original_language=original_language,
        sort=sort,
        upcoming=upcoming,
        parent_safe=parent_safe,
        cert_country=cert_country,
        watch_provider_ids=watch_provider_ids,
        watch_region=watch_region,
        page=1,
    )
    raw, total = await _fetch_tmdb_slice(
        lambda p: tmdb.discover(media_type, {**params_base, "page": p}),
        page=page,
        limit=limit,
    )

    if (
        page == 1
        and len(raw) < min(4, limit)
        and has_keyword_filter
        and (
            fallback_genres
            or origin_country
            or original_language
            or genre_ids
            or upcoming
            or parent_safe
            or watch_provider_ids
        )
    ):
        seen_ids = {int(r["id"]) for r in raw if r.get("id") is not None}
        broad_params = build_discover_params(
            media_type,
            genre_ids=genre_ids or fallback_genres,
            origin_country=origin_country,
            original_language=original_language,
            sort=sort,
            upcoming=upcoming,
            parent_safe=parent_safe,
            cert_country=cert_country,
            watch_provider_ids=watch_provider_ids,
            watch_region=watch_region,
            page=1,
        )
        broad_data = await tmdb.discover(media_type, broad_params)
        for row in broad_data.get("results") or []:
            rid = row.get("id")
            if rid is not None and int(rid) not in seen_ids:
                raw.append(row)
                seen_ids.add(int(rid))
                if len(raw) >= limit:
                    break
        total = max(total, len(raw), int(broad_data.get("total_results") or 0))

    return raw[:limit], total


async def _smart_discover_raw(
    tmdb: TMDBClient,
    media_type: str,
    intent: SmartSearchIntent,
    *,
    page: int,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    """Run TMDB /discover (with optional broadening on page 1) for a parsed category query."""
    if intent.explicit_media and intent.explicit_media != media_type:
        return [], 0

    genre_ids = intent.movie_genre_ids if media_type == "movie" else intent.tv_genre_ids
    kw_phrases = list(intent.keyword_queries)
    if media_type == "tv":
        kw_phrases.extend(intent.tv_extra_keywords)

    keyword_ids = await resolve_keyword_ids(tmdb, kw_phrases)
    fallback_genres = (
        intent.fallback_movie_genres if media_type == "movie" else intent.fallback_tv_genres
    )
    return await _discover_with_fallback(
        tmdb,
        media_type,
        genre_ids=genre_ids,
        keyword_ids=keyword_ids,
        has_keyword_filter=bool(keyword_ids or kw_phrases),
        fallback_genres=fallback_genres,
        origin_country=intent.origin_country,
        original_language=intent.original_language,
        upcoming=intent.upcoming,
        fallback_query=intent.fallback_search_query,
        page=page,
        limit=limit,
    )


@router.get("/genres", response_model=CatalogGenresOut)
async def list_catalog_genres(
    response: Response,
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> CatalogGenresOut:
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    movie_genres, tv_genres = await get_genre_catalog(tmdb)
    return CatalogGenresOut(movie=movie_genres, tv=tv_genres)


@router.get("/search", response_model=PaginatedOut[SearchResultItem])
async def search_catalog(
    q: str = Query(min_length=1, max_length=120),
    media_type: str = Query(default="multi", pattern=r"^(multi|movie|tv)$"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> PaginatedOut[SearchResultItem]:
    if tmdb.is_configured:
        try:
            movie_genres, tv_genres = await get_genre_catalog(tmdb)
            intent = parse_smart_search_query(q, movie_genres, tv_genres)

            if intent.is_category_query:
                if media_type in ("movie", "tv"):
                    raw, total = await _smart_discover_raw(
                        tmdb, media_type, intent, page=page, limit=limit
                    )
                    items = await _map_tmdb_results(
                        db, raw, forced_media_type=media_type, viewer=viewer
                    )
                    return build_paginated(items, total=total, page=page, limit=limit)

                # media_type == "multi"
                if intent.explicit_media in ("movie", "tv"):
                    target = intent.explicit_media
                    raw, total = await _smart_discover_raw(
                        tmdb, target, intent, page=page, limit=limit
                    )
                    items = await _map_tmdb_results(
                        db, raw, forced_media_type=target, viewer=viewer
                    )
                    return build_paginated(items, total=total, page=page, limit=limit)

                half_limit = max(1, (limit + 1) // 2)
                (tv_raw, tv_total), (mv_raw, mv_total) = await asyncio.gather(
                    _smart_discover_raw(tmdb, "tv", intent, page=page, limit=half_limit),
                    _smart_discover_raw(tmdb, "movie", intent, page=page, limit=half_limit),
                )
                combined_raw: list[dict[str, Any]] = []
                for idx in range(max(len(tv_raw), len(mv_raw))):
                    if idx < len(tv_raw):
                        combined_raw.append({**tv_raw[idx], "media_type": "tv"})
                    if idx < len(mv_raw):
                        combined_raw.append({**mv_raw[idx], "media_type": "movie"})
                combined = await _map_tmdb_results(
                    db, combined_raw[:limit], viewer=viewer
                )
                return build_paginated(
                    combined, total=tv_total + mv_total, page=page, limit=limit
                )

            if media_type == "movie":
                raw, total = await _fetch_tmdb_slice(
                    lambda p: tmdb.search_movies(q, page=p), page=page, limit=limit
                )
                items = await _map_tmdb_results(
                    db, raw, forced_media_type="movie", viewer=viewer
                )
            elif media_type == "tv":
                raw, total = await _fetch_tmdb_slice(
                    lambda p: tmdb.search_shows(q, page=p), page=page, limit=limit
                )
                items = await _map_tmdb_results(
                    db, raw, forced_media_type="tv", viewer=viewer
                )
            else:
                raw, total = await _fetch_tmdb_slice(
                    lambda p: tmdb.search_multi(q, page=p),
                    page=page,
                    limit=limit,
                    filter_multi=True,
                )
                items = await _map_tmdb_results(db, raw, viewer=viewer)
            return build_paginated(items, total=total, page=page, limit=limit)
        except TMDBNotConfiguredError:
            pass
        except TMDBError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Fallback local DB search when TMDB_API_KEY is not configured
    like_q = f"%{q}%"
    all_local: list[SearchResultItem] = []
    if media_type in ("multi", "movie"):
        m_res = await db.execute(select(Movie).where(Movie.title.ilike(like_q)))
        for m in m_res.scalars().all():
            all_local.append(
                SearchResultItem(
                    media_type="movie",
                    tmdb_id=m.tmdb_id,
                    title=m.title,
                    year=m.year,
                    release_date=m.release_date,
                    overview=m.overview,
                    poster_path=m.poster_path,
                    local_id=m.id,
                )
            )
    if media_type in ("multi", "tv"):
        s_res = await db.execute(select(Show).where(Show.name.ilike(like_q)))
        for s in s_res.scalars().all():
            all_local.append(
                SearchResultItem(
                    media_type="tv",
                    tmdb_id=s.tmdb_id,
                    title=s.name,
                    year=s.year,
                    release_date=s.first_air_date,
                    overview=s.overview,
                    poster_path=s.poster_path,
                    local_id=s.id,
                )
            )
    total = len(all_local)
    offset = (page - 1) * limit
    sliced_local = await _attach_watchlist_ids(
        db, viewer, all_local[offset : offset + limit]
    )
    return build_paginated(sliced_local, total=total, page=page, limit=limit)


async def _fetch_discover_tmdb_raw(
    tmdb: TMDBClient,
    media_type: str,
    category: str,
    *,
    page: int,
    limit: int,
    genre: str | None = None,
    country: str | None = None,
    theme: str | None = None,
    sort: str | None = None,
    parent_safe: bool = False,
    cert_country: str = "US",
    watch_provider_ids: list[int] | None = None,
    watch_region: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    is_upcoming = category == "upcoming"
    has_filters = bool(
        genre
        or country
        or theme
        or sort
        or parent_safe
        or watch_provider_ids
        or category in ("top_rated", "upcoming")
    )
    if has_filters:
        genre_ids: list[int] = []
        kw_phrases: list[str] = []
        if genre:
            movie_genres, tv_genres = await get_genre_catalog(tmdb)
            genre_ids, extra_kws = resolve_genre_for_media(
                genre, media_type, movie_genres, tv_genres
            )
            kw_phrases.extend(extra_kws)

        fallback_genres: list[int] = []
        if theme:
            t_norm = " ".join(theme.lower().strip().split())
            if t_norm in _THEME_EXPANSIONS:
                t_kws, f_mg, f_tg = _THEME_EXPANSIONS[t_norm]
                kw_phrases.extend(t_kws)
                fallback_genres = f_mg if media_type == "movie" else f_tg
            else:
                kw_phrases.append(t_norm)

        keyword_ids = await resolve_keyword_ids(tmdb, kw_phrases)
        effective_sort = sort or (
            "top_rated" if category == "top_rated" else "popular"
        )
        return await _discover_with_fallback(
            tmdb,
            media_type,
            genre_ids=genre_ids,
            keyword_ids=keyword_ids,
            has_keyword_filter=bool(keyword_ids or theme),
            fallback_genres=fallback_genres,
            origin_country=country,
            sort=effective_sort,
            upcoming=is_upcoming,
            parent_safe=parent_safe,
            cert_country=cert_country,
            watch_provider_ids=watch_provider_ids,
            watch_region=watch_region,
            fallback_query=theme or "",
            page=page,
            limit=limit,
        )

    fetcher = (
        (lambda p: tmdb.trending(media_type, page=p))
        if category == "trending"
        else (lambda p: tmdb.popular(media_type, page=p))
    )
    return await _fetch_tmdb_slice(fetcher, page=page, limit=limit)


async def _discover_local_fallback(
    db: AsyncSession,
    media_type: str,
    *,
    category: str = "trending",
    page: int,
    limit: int,
    viewer: User | None = None,
) -> tuple[list[SearchResultItem], int]:
    offset = (page - 1) * limit
    today = date.today()
    if media_type == "movie":
        base_stmt = select(Movie)
        count_stmt = select(func.count(Movie.id))
        if category == "upcoming":
            base_stmt = base_stmt.where(
                Movie.release_date.is_not(None), Movie.release_date > today
            ).order_by(Movie.release_date.asc())
            count_stmt = count_stmt.where(
                Movie.release_date.is_not(None), Movie.release_date > today
            )
        else:
            base_stmt = base_stmt.order_by(Movie.last_synced_at.desc())

        total = int((await db.execute(count_stmt)).scalar_one() or 0)
        m_res = await db.execute(base_stmt.offset(offset).limit(limit))
        items = [
            SearchResultItem(
                media_type="movie",
                tmdb_id=m.tmdb_id,
                title=m.title,
                year=m.year,
                release_date=m.release_date,
                overview=m.overview,
                poster_path=m.poster_path,
                local_id=m.id,
            )
            for m in m_res.scalars().all()
        ]
        return await _attach_watchlist_ids(db, viewer, items), total

    base_stmt = select(Show)
    count_stmt = select(func.count(Show.id))
    if category == "upcoming":
        base_stmt = base_stmt.where(
            Show.first_air_date.is_not(None), Show.first_air_date > today
        ).order_by(Show.first_air_date.asc())
        count_stmt = count_stmt.where(
            Show.first_air_date.is_not(None), Show.first_air_date > today
        )
    else:
        base_stmt = base_stmt.order_by(Show.last_synced_at.desc())

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    s_res = await db.execute(base_stmt.offset(offset).limit(limit))
    items = [
        SearchResultItem(
            media_type="tv",
            tmdb_id=s.tmdb_id,
            title=s.name,
            year=s.year,
            release_date=s.first_air_date,
            overview=s.overview,
            poster_path=s.poster_path,
            local_id=s.id,
        )
        for s in s_res.scalars().all()
    ]
    return await _attach_watchlist_ids(db, viewer, items), total


@router.get("/discover", response_model=PaginatedOut[SearchResultItem])
async def discover_catalog(
    response: Response,
    media_type: str = Query(default="all", pattern=r"^(all|movie|tv)$"),
    category: str = Query(
        default="trending", pattern=r"^(trending|popular|top_rated|upcoming)$"
    ),
    genre: str | None = Query(default=None, max_length=64),
    country: str | None = Query(
        default=None, min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"
    ),
    theme: str | None = Query(default=None, max_length=80),
    sort: str | None = Query(
        default=None, pattern=r"^(popular|top_rated|newest|soonest)$"
    ),
    parent_safe: bool = Query(default=False),
    cert_country: str = Query(
        default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"
    ),
    my_subscriptions: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> PaginatedOut[SearchResultItem]:
    if viewer is None and not my_subscriptions:
        response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    sub_ids: list[int] | None = None
    sub_region: str | None = None
    if my_subscriptions and viewer is not None:
        raw_subs = getattr(viewer, "streaming_subscriptions", None) or []
        parsed_ids = [
            int(s["provider_id"])
            for s in raw_subs
            if isinstance(s, dict) and s.get("provider_id")
        ]
        if parsed_ids:
            sub_ids = parsed_ids
            sub_region = (getattr(viewer, "watch_region", "US") or "US").upper()

    if tmdb.is_configured:
        try:
            if media_type == "all":
                per_type_limit = max(1, limit // 2)
                (m_raw, m_total), (s_raw, s_total) = await asyncio.gather(
                    _fetch_discover_tmdb_raw(
                        tmdb,
                        "movie",
                        category,
                        page=page,
                        limit=per_type_limit,
                        genre=genre,
                        country=country,
                        theme=theme,
                        sort=sort,
                        parent_safe=parent_safe,
                        cert_country=cert_country,
                        watch_provider_ids=sub_ids,
                        watch_region=sub_region,
                    ),
                    _fetch_discover_tmdb_raw(
                        tmdb,
                        "tv",
                        category,
                        page=page,
                        limit=per_type_limit,
                        genre=genre,
                        country=country,
                        theme=theme,
                        sort=sort,
                        parent_safe=parent_safe,
                        cert_country=cert_country,
                        watch_provider_ids=sub_ids,
                        watch_region=sub_region,
                    ),
                )
                combined_raw: list[dict[str, Any]] = []
                for idx in range(max(len(m_raw), len(s_raw))):
                    if idx < len(s_raw):
                        combined_raw.append({**s_raw[idx], "media_type": "tv"})
                    if idx < len(m_raw):
                        combined_raw.append({**m_raw[idx], "media_type": "movie"})
                combined = await _map_tmdb_results(db, combined_raw, viewer=viewer)
                return build_paginated(
                    combined, total=m_total + s_total, page=page, limit=limit
                )

            raw, total = await _fetch_discover_tmdb_raw(
                tmdb,
                media_type,
                category,
                page=page,
                limit=limit,
                genre=genre,
                country=country,
                theme=theme,
                sort=sort,
                parent_safe=parent_safe,
                cert_country=cert_country,
                watch_provider_ids=sub_ids,
                watch_region=sub_region,
            )
            items = await _map_tmdb_results(
                db, raw, forced_media_type=media_type, viewer=viewer
            )
            return build_paginated(items, total=total, page=page, limit=limit)
        except TMDBNotConfiguredError:
            pass
        except TMDBError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    if media_type == "all":
        per_type_limit = max(1, limit // 2)
        movies, m_total = await _discover_local_fallback(
            db, "movie", category=category, page=page, limit=per_type_limit, viewer=viewer
        )
        shows, s_total = await _discover_local_fallback(
            db, "tv", category=category, page=page, limit=per_type_limit, viewer=viewer
        )
        combined_local: list[SearchResultItem] = []
        for idx in range(max(len(movies), len(shows))):
            if idx < len(shows):
                combined_local.append(shows[idx])
            if idx < len(movies):
                combined_local.append(movies[idx])
        return build_paginated(
            combined_local, total=m_total + s_total, page=page, limit=limit
        )

    items, total = await _discover_local_fallback(
        db, media_type, category=category, page=page, limit=limit, viewer=viewer
    )
    return build_paginated(items, total=total, page=page, limit=limit)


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


def _parse_cast(raw: dict[str, Any], limit: int = 16) -> list[CastMemberOut]:
    agg = (raw.get("aggregate_credits") or {}).get("cast")
    std = (raw.get("credits") or {}).get("cast")
    rows = agg if isinstance(agg, list) and agg else std
    if not isinstance(rows, list):
        return []
    out: list[CastMemberOut] = []
    seen: set[int] = set()
    for item in rows:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        pid = int(item["id"])
        if pid in seen:
            continue
        seen.add(pid)
        char = str(item.get("character") or "").strip()
        if not char and isinstance(item.get("roles"), list):
            char = ", ".join(
                str(r.get("character")).strip()
                for r in item["roles"]
                if isinstance(r, dict) and r.get("character")
            )
        out.append(
            CastMemberOut(
                id=pid,
                name=str(item.get("name") or ""),
                character=char,
                profile_path=str(item.get("profile_path") or ""),
            )
        )
        if len(out) >= limit:
            break
    return out


_KEY_CREW_JOBS = {
    "Director",
    "Creator",
    "Executive Producer",
    "Writer",
    "Screenplay",
    "Story",
    "Showrunner",
}


def _parse_crew(raw: dict[str, Any], limit: int = 10) -> list[CrewMemberOut]:
    out: list[CrewMemberOut] = []
    seen: set[tuple[int, str]] = set()

    created_by = raw.get("created_by")
    if isinstance(created_by, list):
        for c in created_by:
            if not isinstance(c, dict) or c.get("id") is None:
                continue
            pid = int(c["id"])
            key = (pid, "Creator")
            if key in seen:
                continue
            seen.add(key)
            out.append(
                CrewMemberOut(
                    id=pid,
                    name=str(c.get("name") or ""),
                    job="Creator",
                    department="Writing",
                    profile_path=str(c.get("profile_path") or ""),
                )
            )

    rows = (raw.get("credits") or {}).get("crew")
    if not isinstance(rows, list) or not rows:
        rows = (raw.get("aggregate_credits") or {}).get("crew")
    if isinstance(rows, list):
        prioritized: list[tuple[int, CrewMemberOut]] = []
        for idx, item in enumerate(rows):
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            pid = int(item["id"])
            job = str(item.get("job") or "").strip()
            if not job and isinstance(item.get("jobs"), list):
                job_names = [
                    str(j.get("job")).strip()
                    for j in item["jobs"]
                    if isinstance(j, dict) and j.get("job")
                ]
                job = job_names[0] if job_names else ""
            if not job:
                continue
            key = (pid, job)
            if key in seen:
                continue
            seen.add(key)
            priority = 0 if job in _KEY_CREW_JOBS else 1
            prioritized.append(
                (
                    priority * 10000 + idx,
                    CrewMemberOut(
                        id=pid,
                        name=str(item.get("name") or ""),
                        job=job,
                        department=str(item.get("department") or ""),
                        profile_path=str(item.get("profile_path") or ""),
                    ),
                )
            )
        prioritized.sort(key=lambda pair: pair[0])
        for _, member in prioritized:
            out.append(member)
            if len(out) >= limit:
                break

    return out[:limit]


def _parse_trailers(raw: dict[str, Any], limit: int = 6) -> list[TrailerVideoOut]:
    rows = (raw.get("videos") or {}).get("results")
    if not isinstance(rows, list):
        return []
    ranked: list[tuple[tuple[int, int, int], TrailerVideoOut]] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        site = str(item.get("site") or "").strip()
        key = str(item.get("key") or "").strip()
        if not key or key in seen_keys:
            continue
        site_low = site.lower()
        if site_low == "youtube":
            url = f"https://www.youtube.com/watch?v={key}"
        elif site_low == "vimeo":
            url = f"https://vimeo.com/{key}"
        else:
            continue
        seen_keys.add(key)
        vtype = str(item.get("type") or "").strip()
        official = bool(item.get("official"))
        type_rank = 0 if vtype.lower() == "trailer" else (1 if vtype.lower() == "teaser" else 2)
        ranked.append(
            (
                (0 if official else 1, type_rank, idx),
                TrailerVideoOut(
                    id=str(item.get("id") or key),
                    name=str(item.get("name") or "Trailer"),
                    site=site,
                    key=key,
                    type=vtype,
                    official=official,
                    url=url,
                ),
            )
        )
    ranked.sort(key=lambda pair: pair[0])
    return [item for _, item in ranked[:limit]]


async def _fetch_title_extras(
    db: AsyncSession,
    tmdb: TMDBClient,
    media_type: str,
    tmdb_id: int,
    viewer: User | None,
) -> tuple[
    list[CastMemberOut],
    list[CrewMemberOut],
    list[TrailerVideoOut],
    list[SearchResultItem],
]:
    if not tmdb.is_configured or not tmdb_id:
        return [], [], [], []
    try:
        raw = await tmdb.get_title_extras(media_type, tmdb_id)
    except (TMDBNotConfiguredError, TMDBError):
        return [], [], [], []

    cast = _parse_cast(raw)
    crew = _parse_crew(raw)
    trailers = _parse_trailers(raw)

    rec_rows = (raw.get("recommendations") or {}).get("results") or []
    sim_rows = (raw.get("similar") or {}).get("results") or []
    combined_raw: list[dict[str, Any]] = []
    seen_ids: set[int] = {tmdb_id}
    for row in [*rec_rows, *sim_rows]:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        rid = int(row["id"])
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        combined_raw.append(row)
        if len(combined_raw) >= 12:
            break

    similar = await _map_tmdb_results(
        db, combined_raw, forced_media_type=media_type, viewer=viewer
    )
    return cast, crew, trailers, similar


async def _build_movie_detail(
    db: AsyncSession,
    tmdb: TMDBClient,
    movie: Movie,
    viewer: User | None,
) -> MovieDetailOut:
    base = MovieOut.model_validate(movie)
    cast, crew, trailers, similar = await _fetch_title_extras(
        db, tmdb, "movie", movie.tmdb_id, viewer
    )
    return MovieDetailOut(
        **base.model_dump(),
        cast=cast,
        crew=crew,
        trailers=trailers,
        similar=similar,
    )


async def _build_show_detail(
    db: AsyncSession,
    tmdb: TMDBClient,
    show: Show,
    viewer: User | None,
) -> ShowDetailOut:
    base = ShowDetailOut.model_validate(show)
    cast, crew, trailers, similar = await _fetch_title_extras(
        db, tmdb, "tv", show.tmdb_id, viewer
    )
    return base.model_copy(
        update={
            "cast": cast,
            "crew": crew,
            "trailers": trailers,
            "similar": similar,
        }
    )


@router.get("/movies/{movie_id}", response_model=MovieDetailOut)
async def get_movie(
    movie_id: int,
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> MovieDetailOut:
    res = await db.execute(select(Movie).where(Movie.id == movie_id))
    movie = res.scalar_one_or_none()
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")
    return await _build_movie_detail(db, tmdb, movie, viewer)


@router.get("/tmdb/movies/{tmdb_id}", response_model=MovieDetailOut)
async def get_movie_by_tmdb(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> MovieDetailOut:
    """Return movie details from DB, importing from TMDB on the fly if missing."""
    try:
        movie = await get_or_import_movie(db, tmdb_id, tmdb_client=tmdb)
    except TMDBNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TMDBError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await _build_movie_detail(db, tmdb, movie, viewer)


@router.get("/shows/{show_id}", response_model=ShowDetailOut)
async def get_show(
    show_id: int,
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> ShowDetailOut:
    res = await db.execute(
        select(Show)
        .options(selectinload(Show.seasons).selectinload(Season.episodes))
        .where(Show.id == show_id)
    )
    show = res.scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    return await _build_show_detail(db, tmdb, show, viewer)


@router.get("/tmdb/shows/{tmdb_id}", response_model=ShowDetailOut)
async def get_show_by_tmdb(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
    viewer: User | None = Depends(get_optional_user),
) -> ShowDetailOut:
    """Return show details from DB, importing from TMDB on the fly if missing."""
    try:
        show = await get_or_import_show(db, tmdb_id, tmdb_client=tmdb)
    except TMDBNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TMDBError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return await _build_show_detail(db, tmdb, show, viewer)


async def _fetch_tmdb_suitability_raw(
    tmdb: TMDBClient, media_type: str, tmdb_id: int
) -> dict[str, Any]:
    if not tmdb.is_configured or not tmdb_id:
        return {}
    try:
        return await tmdb.get_title_extras(media_type, tmdb_id)
    except (TMDBNotConfiguredError, TMDBError):
        return {}


@router.get("/movies/{movie_id}/suitability", response_model=ContentSuitabilityOut)
async def get_movie_suitability(
    movie_id: int,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> ContentSuitabilityOut:
    """On-demand Parent-Safe & trigger check for a movie (TMDB certifications + DTDD)."""
    movie = (await db.execute(select(Movie).where(Movie.id == movie_id))).scalar_one_or_none()
    if movie is None:
        raise HTTPException(status_code=404, detail="Movie not found")

    tmdb_raw, (dtdd_warnings, dtdd_used) = await asyncio.gather(
        _fetch_tmdb_suitability_raw(tmdb, "movie", movie.tmdb_id),
        fetch_dtdd_warnings(movie.imdb_id),
    )
    return build_content_suitability(
        "movie",
        tmdb_raw,
        region=region,
        dtdd_warnings=dtdd_warnings,
        dtdd_used=dtdd_used,
    )


@router.get("/shows/{show_id}/suitability", response_model=ContentSuitabilityOut)
async def get_show_suitability(
    show_id: int,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    season: int | None = Query(default=None, ge=0),
    episode: int | None = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> ContentSuitabilityOut:
    """On-demand Parent-Safe & trigger check for a show or specific episode."""
    show = (await db.execute(select(Show).where(Show.id == show_id))).scalar_one_or_none()
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    tmdb_raw, (dtdd_warnings, dtdd_used) = await asyncio.gather(
        _fetch_tmdb_suitability_raw(tmdb, "tv", show.tmdb_id),
        fetch_dtdd_warnings(show.imdb_id, season=season, episode=episode),
    )
    return build_content_suitability(
        "tv",
        tmdb_raw,
        region=region,
        dtdd_warnings=dtdd_warnings,
        dtdd_used=dtdd_used,
    )


def _parse_provider_bucket(rows: Any) -> list[WatchProviderItemOut]:
    if not isinstance(rows, list):
        return []
    parsed = [
        WatchProviderItemOut(
            provider_id=int(item["provider_id"]),
            provider_name=str(item.get("provider_name") or ""),
            logo_path=str(item.get("logo_path") or ""),
            display_priority=int(item.get("display_priority") or 0),
        )
        for item in rows
        if isinstance(item, dict) and item.get("provider_id") is not None
    ]
    parsed.sort(key=lambda p: (p.display_priority, p.provider_name))
    return parsed


async def _fetch_watch_providers(
    tmdb: TMDBClient, media_type: str, tmdb_id: int, region: str
) -> WatchProvidersOut:
    region_code = region.upper()
    if not tmdb.is_configured:
        return WatchProvidersOut(tmdb_id=tmdb_id, media_type=media_type, region=region_code)
    try:
        raw = await tmdb.get_watch_providers(media_type, tmdb_id)
    except TMDBNotConfiguredError:
        return WatchProvidersOut(tmdb_id=tmdb_id, media_type=media_type, region=region_code)
    except TMDBError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    results = raw.get("results") or {}
    available_regions = sorted(
        code for code in results.keys() if isinstance(code, str) and len(code) == 2
    )
    region_data = results.get(region_code) or {}

    return WatchProvidersOut(
        tmdb_id=tmdb_id,
        media_type=media_type,
        region=region_code,
        link=region_data.get("link"),
        available_regions=available_regions,
        flatrate=_parse_provider_bucket(region_data.get("flatrate")),
        free=_parse_provider_bucket(region_data.get("free")),
        ads=_parse_provider_bucket(region_data.get("ads")),
        rent=_parse_provider_bucket(region_data.get("rent")),
        buy=_parse_provider_bucket(region_data.get("buy")),
    )


@router.get("/movies/{movie_id}/watch-providers", response_model=WatchProvidersOut)
async def get_movie_watch_providers(
    movie_id: int,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> WatchProvidersOut:
    res = await db.execute(select(Movie.tmdb_id).where(Movie.id == movie_id))
    tmdb_id = res.scalar_one_or_none()
    if tmdb_id is None:
        raise HTTPException(status_code=404, detail="Movie not found")
    return await _fetch_watch_providers(tmdb, "movie", int(tmdb_id), region)


@router.get("/shows/{show_id}/watch-providers", response_model=WatchProvidersOut)
async def get_show_watch_providers(
    show_id: int,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> WatchProvidersOut:
    res = await db.execute(select(Show.tmdb_id).where(Show.id == show_id))
    tmdb_id = res.scalar_one_or_none()
    if tmdb_id is None:
        raise HTTPException(status_code=404, detail="Show not found")
    return await _fetch_watch_providers(tmdb, "tv", int(tmdb_id), region)


@router.get("/tmdb/{media_type}/{tmdb_id}/watch-providers", response_model=WatchProvidersOut)
async def get_tmdb_watch_providers(
    media_type: str,
    tmdb_id: int,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> WatchProvidersOut:
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'tv'")
    return await _fetch_watch_providers(tmdb, media_type, tmdb_id, region)


_DEFAULT_PROVIDERS: list[tuple[int, str, str, int]] = [
    (8, "Netflix", "/pbpMk2JmcoNnQwx5JGpXngfoWtp.jpg", 1),
    (119, "Amazon Prime Video", "/pvske1MyAoymrs5bguRfVqYiM9a.jpg", 2),
    (122, "JioHotstar", "/8b7I3EzWGQqw09BYLP6uN68B3fM.jpg", 3),
    (337, "Disney Plus", "/97yvRBw1GzX7fXprcF80er19ot.jpg", 4),
    (350, "Apple TV+", "/2E03IAZsX4ZaUqM7tXlctEPMGWS.jpg", 5),
    (1899, "Max", "/jbe4gVSfRlbPTdESXhEKpornsfu.jpg", 6),
    (15, "Hulu", "/bxBlRPEPpMVDc4jMhSrTf2339DW.jpg", 7),
    (531, "Paramount Plus", "/h5DcR0J2EESLitnhR8xLG1QymTE.jpg", 8),
    (283, "Crunchyroll", "/mXeC4TrcgdU6ltE9bCBCEORwSQR.jpg", 9),
    (237, "SonyLIV", "/odTur9ffcYj2cxK9kC4S1Q0V2G.jpg", 10),
    (232, "Zee5", "/ajbCmwMJYU2R5zQ3c7B47z6jJ4z.jpg", 11),
    (220, "JioCinema", "/gJ8N0S8zV3oB1eJ5m7t6d5i9t8.jpg", 12),
    (386, "Peacock Premium", "/2aGrp1xw3qhwCYvNGAJZPdjfeeX.jpg", 13),
    (11, "MUBI", "/bVR4Z1LCHY7gidXAJF5pDvK4nM6.jpg", 14),
]


@router.get("/providers", response_model=list[WatchProviderItemOut])
async def list_watch_provider_catalog(
    response: Response,
    region: str = Query(default="US", min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[WatchProviderItemOut]:
    """List streaming providers available for a region (with curated popular fallback)."""
    response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
    region_code = region.strip().upper() or "US"
    by_id: dict[int, WatchProviderItemOut] = {}

    if tmdb.is_configured:
        try:
            m_res, tv_res = await asyncio.gather(
                tmdb.get_watch_provider_catalog("movie", region_code),
                tmdb.get_watch_provider_catalog("tv", region_code),
            )
            for row in [*(m_res.get("results") or []), *(tv_res.get("results") or [])]:
                if not isinstance(row, dict) or row.get("provider_id") is None:
                    continue
                pid = int(row["provider_id"])
                prio = int(row.get("display_priority") or 999)
                existing = by_id.get(pid)
                if existing is None or prio < existing.display_priority:
                    by_id[pid] = WatchProviderItemOut(
                        provider_id=pid,
                        provider_name=str(row.get("provider_name") or ""),
                        logo_path=str(row.get("logo_path") or ""),
                        display_priority=prio,
                    )
        except (TMDBNotConfiguredError, TMDBError):
            pass

    if not by_id:
        for pid, name, logo, prio in _DEFAULT_PROVIDERS:
            by_id[pid] = WatchProviderItemOut(
                provider_id=pid,
                provider_name=name,
                logo_path=logo,
                display_priority=prio,
            )

    out = list(by_id.values())
    out.sort(key=lambda p: (p.display_priority, p.provider_name))
    return out[:120]
