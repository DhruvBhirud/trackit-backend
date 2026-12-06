import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.deps import trakt_current_user, trakt_headers
from app.compat.ids import (
    episode_to_trakt,
    movie_to_trakt,
    resolve_episode,
    resolve_movie,
    resolve_show,
    show_to_trakt,
)
from app.compat.schemas import ScrobbleIn, format_trakt_datetime
from app.database import get_db, get_redis
from app.deps import get_tmdb_client
from app.models import Episode, Movie, PlaybackProgress, Show, User, utcnow
from app.services.tmdb_client import TMDBClient
from app.services.tracking_service import HistoryService, upsert_playback_progress

router = APIRouter(
    prefix="/scrobble",
    tags=["compat-scrobble"],
    dependencies=[Depends(trakt_headers)],
)

# In-memory fallback for environments where Redis isn't reachable (e.g. isolated unit tests)
_memory_scrobble_store: dict[str, tuple[str, datetime]] = {}
_use_memory_store_only: bool = False


async def _cache_set(key: str, value: str, ttl_seconds: int) -> None:
    if not _use_memory_store_only:
        try:
            redis = get_redis()
            await redis.set(key, value, ex=max(60, ttl_seconds))
            return
        except Exception:
            pass
    _memory_scrobble_store[key] = (
        value,
        utcnow() + timedelta(seconds=max(60, ttl_seconds)),
    )


async def _cache_get(key: str) -> str | None:
    if not _use_memory_store_only:
        try:
            redis = get_redis()
            val = await redis.get(key)
            if val is not None:
                return val
        except Exception:
            pass
    entry = _memory_scrobble_store.get(key)
    if entry is None:
        return None
    val, exp = entry
    if exp < utcnow():
        _memory_scrobble_store.pop(key, None)
        return None
    return val


async def _resolve_scrobble_target(
    db: AsyncSession, body: ScrobbleIn, tmdb: TMDBClient
) -> tuple[str, Movie | None, Episode | None, Show | None]:
    if body.movie is not None:
        movie = await resolve_movie(db, body.movie.ids, tmdb=tmdb)
        if movie is None:
            raise HTTPException(status_code=404, detail="Movie not found")
        return "movie", movie, None, None

    if body.episode is not None:
        show: Show | None = None
        if body.show is not None:
            show = await resolve_show(db, body.show.ids, tmdb=tmdb)
        ep = await resolve_episode(
            db,
            body.episode.ids,
            tmdb=tmdb,
            show=show,
            season_number=body.episode.season,
            episode_number=body.episode.number,
        )
        if ep is None:
            raise HTTPException(status_code=404, detail="Episode not found")
        if show is None:
            show = await db.get(Show, ep.show_id)
        return "episode", None, ep, show

    raise HTTPException(status_code=422, detail="Either movie or episode must be provided")


def _build_scrobble_response(
    *,
    action: str,
    progress: float,
    item_id: int,
    item_type: str,
    movie: Movie | None,
    episode: Episode | None,
    show: Show | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": item_id,
        "action": action,
        "progress": progress,
        "sharing": {"twitter": False, "mastodon": False, "tumblr": False},
    }
    if item_type == "movie" and movie is not None:
        payload["movie"] = movie_to_trakt(movie)
    elif item_type == "episode" and episode is not None:
        payload["episode"] = episode_to_trakt(episode)
        if show is not None:
            payload["show"] = show_to_trakt(show)
    return payload


@router.post("/start")
async def scrobble_start(
    body: ScrobbleIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    item_type, movie, ep, show = await _resolve_scrobble_target(db, body, tmdb)
    target_id = movie.id if movie is not None else ep.id
    runtime_min = (
        (movie.runtime if movie else None)
        or (ep.runtime if ep else None)
        or (show.runtime if show else None)
        or 45
    )
    remaining_sec = max(60, int(runtime_min * 60 * max(0.1, (100.0 - body.progress) / 100.0)))
    key = f"watching:{user.id}:{item_type}:{target_id}"
    await _cache_set(
        key,
        json.dumps({"progress": body.progress, "started_at": format_trakt_datetime(utcnow())}),
        remaining_sec,
    )
    return _build_scrobble_response(
        action="start",
        progress=body.progress,
        item_id=target_id,
        item_type=item_type,
        movie=movie,
        episode=ep,
        show=show,
    )


@router.post("/pause")
async def scrobble_pause(
    body: ScrobbleIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, Any]:
    item_type, movie, ep, show = await _resolve_scrobble_target(db, body, tmdb)
    pb = await upsert_playback_progress(
        db,
        user_id=user.id,
        item_type=item_type,
        progress=body.progress,
        movie_id=movie.id if movie else None,
        episode_id=ep.id if ep else None,
    )
    await db.commit()
    return _build_scrobble_response(
        action="pause",
        progress=pb.progress,
        item_id=pb.id,
        item_type=item_type,
        movie=movie,
        episode=ep,
        show=show,
    )


@router.post("/stop", status_code=201)
async def scrobble_stop(
    body: ScrobbleIn,
    user: User = Depends(trakt_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
):
    item_type, movie, ep, show = await _resolve_scrobble_target(db, body, tmdb)
    target_id = movie.id if movie is not None else ep.id

    if body.progress >= 80.0:
        dedup_key = f"scrobble_dedup:{user.id}:{item_type}:{target_id}"
        existing_dedup = await _cache_get(dedup_key)
        if existing_dedup is not None:
            data = json.loads(existing_dedup)
            return JSONResponse(status_code=409, content=data)

        svc = HistoryService(db, user.id)
        if item_type == "movie" and movie is not None:
            entry = await svc.add_movie(movie, action="scrobble")
            await db.execute(
                delete(PlaybackProgress).where(
                    PlaybackProgress.user_id == user.id,
                    PlaybackProgress.item_type == "movie",
                    PlaybackProgress.movie_id == movie.id,
                )
            )
            runtime_min = movie.runtime or 100
        else:
            entry = await svc.add_episode(ep, action="scrobble")
            await db.execute(
                delete(PlaybackProgress).where(
                    PlaybackProgress.user_id == user.id,
                    PlaybackProgress.item_type == "episode",
                    PlaybackProgress.episode_id == ep.id,
                )
            )
            runtime_min = (ep.runtime if ep else None) or (show.runtime if show else None) or 45

        await db.commit()
        now = datetime.now(UTC)
        ttl = max(300, int(runtime_min * 60))
        expires_at = now + timedelta(seconds=ttl)
        await _cache_set(
            dedup_key,
            json.dumps(
                {
                    "watched_at": format_trakt_datetime(now),
                    "expires_at": format_trakt_datetime(expires_at),
                }
            ),
            ttl,
        )
        return _build_scrobble_response(
            action="scrobble",
            progress=body.progress,
            item_id=entry.id,
            item_type=item_type,
            movie=movie,
            episode=ep,
            show=show,
        )

    pb = await upsert_playback_progress(
        db,
        user_id=user.id,
        item_type=item_type,
        progress=body.progress,
        movie_id=movie.id if movie else None,
        episode_id=ep.id if ep else None,
    )
    await db.commit()
    return _build_scrobble_response(
        action="pause",
        progress=pb.progress,
        item_id=pb.id,
        item_type=item_type,
        movie=movie,
        episode=ep,
        show=show,
    )
