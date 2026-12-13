from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.compat.deps import trakt_current_user, trakt_headers
from app.compat.ids import episode_to_trakt, show_to_trakt
from app.database import get_db
from app.models import Episode, User, UserShowProgress, WatchlistItem

router = APIRouter(
    prefix="/calendars",
    tags=["compat-calendars"],
    dependencies=[Depends(trakt_headers)],
)


@router.get("/my/shows/{start_date}/{days}")
async def my_shows_calendar(
    start_date: date,
    days: int,
    extended: str | None = Query(default=None),
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    if days < 1 or days > 31:
        raise HTTPException(status_code=400, detail="days must be between 1 and 31")
    end_date = start_date + timedelta(days=days - 1)

    prog_ids = set(
        (
            await db.execute(
                select(UserShowProgress.show_id).where(
                    UserShowProgress.user_id == user.id,
                    UserShowProgress.hidden.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    wl_ids = set(
        (
            await db.execute(
                select(WatchlistItem.show_id).where(
                    WatchlistItem.user_id == user.id,
                    WatchlistItem.item_type == "show",
                    WatchlistItem.show_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    followed_ids = [sid for sid in (prog_ids | wl_ids) if sid is not None]
    if not followed_ids:
        return []

    ep_res = await db.execute(
        select(Episode)
        .options(selectinload(Episode.show))
        .where(
            Episode.show_id.in_(followed_ids),
            Episode.air_date >= start_date,
            Episode.air_date <= end_date,
        )
        .order_by(Episode.air_date.asc(), Episode.season_number.asc(), Episode.episode_number.asc())
    )
    out = []
    for ep in ep_res.scalars().all():
        out.append(
            {
                "first_aired": f"{ep.air_date.isoformat()}T00:00:00.000Z" if ep.air_date else None,
                "episode": episode_to_trakt(ep, extended=extended),
                "show": show_to_trakt(ep.show, extended=extended) if ep.show else None,
            }
        )
    return out
