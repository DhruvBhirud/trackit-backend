from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.compat.deps import trakt_current_user, trakt_headers
from app.compat.ids import episode_to_trakt, resolve_show_by_path_id, show_to_trakt
from app.compat.pagination import PaginationParams, set_pagination_headers
from app.compat.schemas import format_trakt_datetime
from app.database import get_db
from app.deps import get_tmdb_client
from app.models import Episode, Season, Show, User, WatchHistory, utcnow
from app.services.tmdb_client import TMDBClient, TMDBError
from app.services.tracking_service import HistoryService

router = APIRouter(
    prefix="/shows",
    tags=["compat-shows"],
    dependencies=[Depends(trakt_headers)],
)


@router.get("/trending")
async def trending_shows(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    cutoff = utcnow() - timedelta(days=30)
    res = await db.execute(
        select(Episode.show_id, func.count(WatchHistory.id).label("watchers"))
        .select_from(WatchHistory)
        .join(Episode, WatchHistory.episode_id == Episode.id)
        .where(WatchHistory.item_type == "episode", WatchHistory.watched_at >= cutoff)
        .group_by(Episode.show_id)
        .order_by(func.count(WatchHistory.id).desc())
        .limit(pagination.limit)
    )
    rows = res.all()
    if rows:
        s_ids = [r.show_id for r in rows]
        s_res = await db.execute(select(Show).where(Show.id.in_(s_ids)))
        by_id = {s.id: s for s in s_res.scalars().all()}
        out = [
            {
                "watchers": int(r.watchers),
                "show": show_to_trakt(by_id[r.show_id], extended=extended),
            }
            for r in rows
            if r.show_id in by_id
        ]
        set_pagination_headers(response, pagination.page, pagination.limit, len(out))
        return out

    if tmdb.is_configured:
        try:
            data = await tmdb.trending("tv", page=pagination.page)
            out = []
            for r in data.get("results", [])[: pagination.limit]:
                date_str = r.get("first_air_date") or ""
                year = int(date_str[:4]) if len(date_str) >= 4 else None
                out.append(
                    {
                        "watchers": int(r.get("popularity") or 1),
                        "show": {
                            "title": r.get("name") or "",
                            "year": year,
                            "ids": {"tmdb": int(r["id"])},
                        },
                    }
                )
            set_pagination_headers(response, pagination.page, pagination.limit, len(out))
            return out
        except TMDBError:
            pass

    all_shows = (
        await db.execute(select(Show).offset(pagination.offset).limit(pagination.limit))
    ).scalars().all()
    out = [{"watchers": 1, "show": show_to_trakt(s, extended=extended)} for s in all_shows]
    set_pagination_headers(response, pagination.page, pagination.limit, len(out))
    return out


@router.get("/popular")
async def popular_shows(
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    if tmdb.is_configured:
        try:
            data = await tmdb.popular("tv", page=pagination.page)
            out = []
            for r in data.get("results", [])[: pagination.limit]:
                date_str = r.get("first_air_date") or ""
                year = int(date_str[:4]) if len(date_str) >= 4 else None
                out.append(
                    {
                        "title": r.get("name") or "",
                        "year": year,
                        "ids": {"tmdb": int(r["id"])},
                    }
                )
            set_pagination_headers(response, pagination.page, pagination.limit, len(out))
            return out
        except TMDBError:
            pass

    all_shows = (
        await db.execute(select(Show).offset(pagination.offset).limit(pagination.limit))
    ).scalars().all()
    out = [show_to_trakt(s, extended=extended) for s in all_shows]
    set_pagination_headers(response, pagination.page, pagination.limit, len(out))
    return out


@router.get("/{show_id}")
async def get_show(
    show_id: str,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    return show_to_trakt(show, extended=extended)


@router.get("/{show_id}/seasons")
async def get_show_seasons(
    show_id: str,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> list[dict[str, Any]]:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    res = await db.execute(
        select(Season)
        .options(selectinload(Season.episodes))
        .where(Season.show_id == show.id)
        .order_by(Season.tmdb_season_number)
    )
    seasons = res.scalars().all()
    include_episodes = bool(extended and "episodes" in extended)
    out = []
    for s in seasons:
        item: dict[str, Any] = {
            "number": s.tmdb_season_number,
            "ids": {"trakt": s.id},
            "title": s.name or f"Season {s.tmdb_season_number}",
            "episode_count": s.episode_count,
        }
        if extended and "full" in extended:
            item["overview"] = s.overview
            item["first_aired"] = (
                f"{s.air_date.isoformat()}T00:00:00.000Z" if s.air_date else None
            )
        if include_episodes:
            item["episodes"] = [
                episode_to_trakt(ep, extended=extended)
                for ep in sorted(s.episodes, key=lambda e: e.episode_number)
            ]
        out.append(item)
    return out


@router.get("/{show_id}/seasons/{season_number}/episodes/{episode_number}")
async def get_show_episode(
    show_id: str,
    season_number: int,
    episode_number: int,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    res = await db.execute(
        select(Episode).where(
            Episode.show_id == show.id,
            Episode.season_number == season_number,
            Episode.episode_number == episode_number,
        )
    )
    ep = res.scalar_one_or_none()
    if ep is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    return episode_to_trakt(ep, extended=extended)


@router.get("/{show_id}/progress/watched")
async def get_show_watched_progress(
    show_id: str,
    specials: bool = Query(default=False),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")

    svc = HistoryService(db, user.id)
    detail = await svc.get_show_progress_detail(show, include_specials=specials)

    seasons_formatted = []
    for s in detail["seasons"]:
        seasons_formatted.append(
            {
                "number": s["number"],
                "title": s["title"],
                "aired": s["aired"],
                "completed": s["completed"],
                "episodes": [
                    {
                        "number": e["number"],
                        "completed": e["completed"],
                        "last_watched_at": format_trakt_datetime(e["last_watched_at"]),
                    }
                    for e in s["episodes"]
                ],
            }
        )

    return {
        "aired": detail["aired"],
        "completed": detail["completed"],
        "last_watched_at": format_trakt_datetime(detail["last_watched_at"]),
        "reset_at": format_trakt_datetime(detail["reset_at"]),
        "seasons": seasons_formatted,
        "hidden_seasons": detail["hidden_seasons"],
        "next_episode": (
            episode_to_trakt(detail["next_episode"])
            if detail["next_episode"] is not None
            else None
        ),
        "last_episode": (
            episode_to_trakt(detail["last_episode"])
            if detail["last_episode"] is not None
            else None
        ),
    }


@router.get("/{show_id}/next_episode")
async def get_show_next_episode(
    show_id: str,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any] | None:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    today = date.today()
    res = await db.execute(
        select(Episode)
        .where(
            Episode.show_id == show.id,
            Episode.season_number > 0,
            Episode.air_date >= today,
        )
        .order_by(Episode.air_date.asc(), Episode.season_number.asc(), Episode.episode_number.asc())
        .limit(1)
    )
    ep = res.scalar_one_or_none()
    return episode_to_trakt(ep, extended=extended) if ep else None


@router.get("/{show_id}/last_episode")
async def get_show_last_episode(
    show_id: str,
    extended: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any] | None:
    show = await resolve_show_by_path_id(db, show_id, tmdb=tmdb)
    if show is None:
        raise HTTPException(status_code=404, detail="Show not found")
    today = date.today()
    res = await db.execute(
        select(Episode)
        .where(
            Episode.show_id == show.id,
            Episode.season_number > 0,
            Episode.air_date <= today,
        )
        .order_by(
            Episode.air_date.desc(), Episode.season_number.desc(), Episode.episode_number.desc()
        )
        .limit(1)
    )
    ep = res.scalar_one_or_none()
    return episode_to_trakt(ep, extended=extended) if ep else None
