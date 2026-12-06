from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.deps import trakt_current_user, trakt_headers, trakt_optional_user
from app.compat.pagination import PaginationParams
from app.compat.routers.sync import _get_ratings, _get_watchlist, _query_history, watched_shows
from app.compat.schemas import format_trakt_datetime
from app.database import get_db
from app.models import User
from app.services.tracking_service import compute_user_stats

router = APIRouter(
    prefix="/users",
    tags=["compat-users"],
    dependencies=[Depends(trakt_headers)],
)


async def _resolve_target_user(
    db: AsyncSession, user_id_or_me: str, current: User | None
) -> User:
    if user_id_or_me == "me":
        if current is None:
            raise HTTPException(status_code=401, detail="Authentication required for /users/me")
        return current
    res = await db.execute(select(User).where(User.username == user_id_or_me))
    target = res.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    return target


@router.get("/settings")
async def get_user_settings(user: User = Depends(trakt_current_user)) -> dict[str, Any]:
    return {
        "user": {
            "username": user.username,
            "private": False,
            "name": user.display_name or user.username,
            "vip": False,
            "vip_ep": False,
            "ids": {"slug": user.username},
            "joined_at": format_trakt_datetime(user.created_at),
            "location": None,
            "about": None,
            "gender": None,
            "age": None,
            "images": {"avatar": {"full": ""}},
        },
        "account": {
            "timezone": user.timezone,
            "date_format": user.date_format,
            "time_24hr": False,
            "cover_image": None,
        },
        "connections": {
            "facebook": False,
            "twitter": False,
            "mastodon": False,
            "google": False,
            "tumblr": False,
            "medium": False,
            "slack": False,
            "apple": False,
            "dropbox": False,
            "microsoft": False,
        },
        "sharing_text": {
            "watching": "I'm watching [item]",
            "watched": "I just watched [item]",
            "rated": None,
        },
        "limits": {
            "list": {"count": 100, "item_count": 1000},
            "watchlist": {"item_count": 1000},
            "favorites": {"item_count": 1000},
        },
    }


@router.get("/{target_id}/history")
async def get_user_history(
    target_id: str,
    response: Response,
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    current: User | None = Depends(trakt_optional_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    target = await _resolve_target_user(db, target_id, current)
    return await _query_history(
        db, target, response, pagination, start_at=start_at, end_at=end_at, extended=extended
    )


@router.get("/{target_id}/watched/shows")
async def get_user_watched_shows(
    target_id: str,
    response: Response,
    extended: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    current: User | None = Depends(trakt_optional_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    target = await _resolve_target_user(db, target_id, current)
    return await watched_shows(
        response=response, extended=extended, page=page, limit=limit, user=target, db=db
    )


@router.get("/{target_id}/watchlist")
async def get_user_watchlist(
    target_id: str,
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    current: User | None = Depends(trakt_optional_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    target = await _resolve_target_user(db, target_id, current)
    return await _get_watchlist(db, target, response, pagination, extended=extended)


@router.get("/{target_id}/ratings")
async def get_user_ratings(
    target_id: str,
    response: Response,
    extended: str | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    current: User | None = Depends(trakt_optional_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    target = await _resolve_target_user(db, target_id, current)
    return await _get_ratings(db, target, response, pagination, extended=extended)


@router.get("/{target_id}/stats")
async def get_user_stats(
    target_id: str,
    current: User | None = Depends(trakt_optional_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    target = await _resolve_target_user(db, target_id, current)
    stats = await compute_user_stats(db, target.id)
    return {
        "movies": {
            "plays": stats["movies_watched"],
            "watched": stats["movies_watched"],
            "minutes": stats["total_watch_minutes"],
            "collected": 0,
            "ratings": stats["ratings_count"],
            "comments": 0,
        },
        "shows": {
            "watched": stats["shows_watching"] + stats["shows_completed"],
            "collected": 0,
            "ratings": 0,
            "comments": 0,
        },
        "seasons": {"ratings": 0, "comments": 0},
        "episodes": {
            "plays": stats["episodes_watched"],
            "watched": stats["episodes_watched"],
            "minutes": stats["total_watch_minutes"],
            "collected": 0,
            "ratings": 0,
            "comments": 0,
        },
        "network": {"friends": 0, "followers": 0, "following": 0},
        "ratings": {"total": stats["ratings_count"], "distribution": {}},
    }
