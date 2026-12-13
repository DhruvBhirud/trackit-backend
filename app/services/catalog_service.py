import asyncio
import re
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Episode, Movie, Season, Show, utcnow
from app.services.tmdb_client import TMDBClient


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _base_slug(title: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return cleaned or "item"


async def _unique_slug(
    db: AsyncSession, model: type[Movie] | type[Show], title: str, year: int | None, tmdb_id: int
) -> str:
    base = _base_slug(title)
    candidates = [base]
    if year:
        candidates.append(f"{base}-{year}")
    candidates.append(f"{base}-{tmdb_id}")

    existing_rows = (
        await db.execute(select(model.slug).where(model.slug.in_(candidates)))
    ).scalars().all()
    taken = set(existing_rows)
    for candidate in candidates:
        if candidate not in taken:
            return candidate
    return f"{base}-{tmdb_id}"


async def get_or_import_movie(
    db: AsyncSession,
    tmdb_id: int,
    *,
    tmdb_client: TMDBClient | None = None,
    force_refresh: bool = False,
) -> Movie:
    result = await db.execute(select(Movie).where(Movie.tmdb_id == tmdb_id))
    existing = result.scalar_one_or_none()
    if existing is not None and not force_refresh:
        return existing

    client = tmdb_client or TMDBClient()
    data = await client.get_movie(tmdb_id)
    try:
        return await upsert_movie_from_tmdb_data(db, data, existing=existing)
    except IntegrityError:
        await db.rollback()
        retry = (
            await db.execute(select(Movie).where(Movie.tmdb_id == tmdb_id))
        ).scalar_one_or_none()
        if retry is not None:
            return retry
        raise


async def upsert_movie_from_tmdb_data(
    db: AsyncSession, data: dict[str, Any], *, existing: Movie | None = None
) -> Movie:
    tmdb_id = int(data["id"])
    if existing is None:
        res = await db.execute(select(Movie).where(Movie.tmdb_id == tmdb_id))
        existing = res.scalar_one_or_none()

    title = data.get("title") or data.get("original_title") or f"Movie {tmdb_id}"
    release_date = parse_date(data.get("release_date"))
    year = release_date.year if release_date else None
    ext = data.get("external_ids") or {}
    imdb_id = ext.get("imdb_id") or data.get("imdb_id") or None
    tvdb_id = ext.get("tvdb_id") or None

    if existing is None:
        slug = await _unique_slug(db, Movie, title, year, tmdb_id)
        existing = Movie(tmdb_id=tmdb_id, slug=slug, title=title)
        db.add(existing)

    existing.title = title
    existing.year = year
    existing.imdb_id = imdb_id or existing.imdb_id
    existing.tvdb_id = int(tvdb_id) if tvdb_id else existing.tvdb_id
    existing.overview = data.get("overview") or ""
    existing.poster_path = data.get("poster_path") or ""
    existing.backdrop_path = data.get("backdrop_path") or ""
    existing.runtime = data.get("runtime")
    existing.release_date = release_date
    existing.raw_data = data
    existing.last_synced_at = utcnow()

    await db.commit()
    await db.refresh(existing)
    return existing


async def get_or_import_show(
    db: AsyncSession,
    tmdb_id: int,
    *,
    tmdb_client: TMDBClient | None = None,
    force_refresh: bool = False,
) -> Show:
    result = await db.execute(
        select(Show)
        .options(selectinload(Show.seasons).selectinload(Season.episodes))
        .where(Show.tmdb_id == tmdb_id)
    )
    existing = result.scalar_one_or_none()
    if existing is not None and not force_refresh:
        return existing

    client = tmdb_client or TMDBClient()
    data = await client.get_show(tmdb_id)
    season_nums = [
        int(s["season_number"])
        for s in data.get("seasons", [])
        if s.get("season_number") is not None
    ]
    seasons_payload: list[dict[str, Any]] = (
        list(
            await asyncio.gather(
                *(client.get_season(tmdb_id, s_num) for s_num in season_nums)
            )
        )
        if season_nums
        else []
    )

    try:
        return await upsert_show_from_tmdb_data(db, data, seasons_payload, existing=existing)
    except IntegrityError:
        await db.rollback()
        retry = (
            await db.execute(
                select(Show)
                .options(selectinload(Show.seasons).selectinload(Season.episodes))
                .where(Show.tmdb_id == tmdb_id)
            )
        ).scalar_one_or_none()
        if retry is not None:
            return retry
        raise


async def upsert_show_from_tmdb_data(
    db: AsyncSession,
    data: dict[str, Any],
    seasons_payload: list[dict[str, Any]],
    *,
    existing: Show | None = None,
) -> Show:
    tmdb_id = int(data["id"])
    if existing is None:
        res = await db.execute(
            select(Show)
            .options(selectinload(Show.seasons).selectinload(Season.episodes))
            .where(Show.tmdb_id == tmdb_id)
        )
        existing = res.scalar_one_or_none()

    name = data.get("name") or data.get("original_name") or f"Show {tmdb_id}"
    first_air_date = parse_date(data.get("first_air_date"))
    year = first_air_date.year if first_air_date else None
    ext = data.get("external_ids") or {}
    imdb_id = ext.get("imdb_id") or None
    tvdb_id = ext.get("tvdb_id") or None
    runtimes = data.get("episode_run_time") or []
    default_runtime = int(runtimes[0]) if runtimes else None

    if existing is None:
        slug = await _unique_slug(db, Show, name, year, tmdb_id)
        existing = Show(tmdb_id=tmdb_id, slug=slug, name=name)
        db.add(existing)
        await db.flush()

    existing.name = name
    existing.year = year
    existing.imdb_id = imdb_id or existing.imdb_id
    existing.tvdb_id = int(tvdb_id) if tvdb_id else existing.tvdb_id
    existing.overview = data.get("overview") or ""
    existing.poster_path = data.get("poster_path") or ""
    existing.backdrop_path = data.get("backdrop_path") or ""
    existing.status = data.get("status") or ""
    existing.total_episodes = int(data.get("number_of_episodes") or 0)
    existing.runtime = default_runtime
    existing.first_air_date = first_air_date
    existing.raw_data = data
    existing.last_synced_at = utcnow()
    await db.flush()

    existing_seasons_res = await db.execute(select(Season).where(Season.show_id == existing.id))
    season_by_num = {s.tmdb_season_number: s for s in existing_seasons_res.scalars().all()}

    existing_eps_res = await db.execute(select(Episode).where(Episode.show_id == existing.id))
    ep_by_key = {(e.season_number, e.episode_number): e for e in existing_eps_res.scalars().all()}

    new_seasons_created = False
    season_records: list[tuple[Season, list[dict[str, Any]]]] = []
    for s_data in seasons_payload:
        s_num = int(s_data.get("season_number", 0))
        eps_list = s_data.get("episodes") or []
        season = season_by_num.get(s_num)
        if season is None:
            season = Season(show_id=existing.id, tmdb_season_number=s_num)
            db.add(season)
            season_by_num[s_num] = season
            new_seasons_created = True

        season.name = s_data.get("name") or f"Season {s_num}"
        season.overview = s_data.get("overview") or ""
        season.poster_path = s_data.get("poster_path") or ""
        season.episode_count = len(eps_list) or int(s_data.get("episode_count") or 0)
        season.air_date = parse_date(s_data.get("air_date"))
        season_records.append((season, eps_list))

    if new_seasons_created:
        await db.flush()

    for season, eps_list in season_records:
        s_num = season.tmdb_season_number
        for ep_data in eps_list:
            ep_num = int(ep_data.get("episode_number", 0))
            ep = ep_by_key.get((s_num, ep_num))
            if ep is None:
                ep = Episode(
                    season_id=season.id,
                    show_id=existing.id,
                    season_number=s_num,
                    episode_number=ep_num,
                )
                db.add(ep)
                ep_by_key[(s_num, ep_num)] = ep

            ep.season_id = season.id
            ep.tmdb_episode_id = ep_data.get("id")
            ep.name = ep_data.get("name") or f"Episode {ep_num}"
            ep.overview = ep_data.get("overview") or ""
            ep.air_date = parse_date(ep_data.get("air_date"))
            ep.runtime = ep_data.get("runtime") or default_runtime
            ep.still_path = ep_data.get("still_path") or ""
            ep_ext = ep_data.get("external_ids") or {}
            if ep_ext.get("imdb_id"):
                ep.imdb_id = ep_ext["imdb_id"]
            if ep_ext.get("tvdb_id"):
                ep.tvdb_id = int(ep_ext["tvdb_id"])

    await db.commit()
    res = await db.execute(
        select(Show)
        .options(selectinload(Show.seasons).selectinload(Season.episodes))
        .where(Show.id == existing.id)
    )
    return res.scalar_one()
