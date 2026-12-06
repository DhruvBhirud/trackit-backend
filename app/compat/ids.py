from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.schemas import TraktIds, format_trakt_datetime
from app.models import Episode, Movie, Show
from app.services.catalog_service import get_or_import_movie, get_or_import_show
from app.services.tmdb_client import TMDBClient, TMDBError


def movie_to_trakt(movie: Movie, *, extended: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "title": movie.title,
        "year": movie.year,
        "ids": {
            "trakt": movie.id,
            "slug": movie.slug,
            "imdb": movie.imdb_id,
            "tmdb": movie.tmdb_id,
            "tvdb": movie.tvdb_id,
        },
    }
    if extended and "full" in extended:
        data.update(
            {
                "overview": movie.overview,
                "released": movie.release_date.isoformat() if movie.release_date else None,
                "runtime": movie.runtime,
                "updated_at": format_trakt_datetime(movie.last_synced_at),
            }
        )
    return data


def show_to_trakt(show: Show, *, extended: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "title": show.name,
        "year": show.year,
        "ids": {
            "trakt": show.id,
            "slug": show.slug,
            "imdb": show.imdb_id,
            "tmdb": show.tmdb_id,
            "tvdb": show.tvdb_id,
        },
    }
    if extended and "full" in extended:
        data.update(
            {
                "overview": show.overview,
                "first_aired": (
                    f"{show.first_air_date.isoformat()}T00:00:00.000Z"
                    if show.first_air_date
                    else None
                ),
                "runtime": show.runtime,
                "status": show.status.lower() if show.status else None,
                "aired_episodes": show.total_episodes,
                "updated_at": format_trakt_datetime(show.last_synced_at),
            }
        )
    return data


def episode_to_trakt(ep: Episode, *, extended: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "season": ep.season_number,
        "number": ep.episode_number,
        "title": ep.name,
        "ids": {
            "trakt": ep.id,
            "tvdb": ep.tvdb_id,
            "imdb": ep.imdb_id,
            "tmdb": ep.tmdb_episode_id,
        },
    }
    if extended and "full" in extended:
        data.update(
            {
                "overview": ep.overview,
                "first_aired": (
                    f"{ep.air_date.isoformat()}T00:00:00.000Z" if ep.air_date else None
                ),
                "runtime": ep.runtime,
            }
        )
    return data


async def resolve_movie(
    db: AsyncSession,
    ids: TraktIds,
    tmdb: TMDBClient | None = None,
) -> Movie | None:
    if ids.trakt is not None:
        res = await db.execute(select(Movie).where(Movie.id == ids.trakt))
        m = res.scalar_one_or_none()
        if m is not None:
            return m
    if ids.imdb:
        res = await db.execute(select(Movie).where(Movie.imdb_id == ids.imdb))
        m = res.scalar_one_or_none()
        if m is not None:
            return m
    if ids.tmdb is not None:
        res = await db.execute(select(Movie).where(Movie.tmdb_id == ids.tmdb))
        m = res.scalar_one_or_none()
        if m is not None:
            return m
    if ids.tvdb is not None:
        res = await db.execute(select(Movie).where(Movie.tvdb_id == ids.tvdb))
        m = res.scalar_one_or_none()
        if m is not None:
            return m
    if ids.slug:
        res = await db.execute(select(Movie).where(Movie.slug == ids.slug))
        m = res.scalar_one_or_none()
        if m is not None:
            return m

    client = tmdb or TMDBClient()
    if not client.is_configured:
        return None
    try:
        if ids.tmdb is not None:
            return await get_or_import_movie(db, ids.tmdb, tmdb_client=client)
        if ids.imdb:
            found = await client.find_by_external_id(ids.imdb, "imdb_id")
            results = found.get("movie_results") or []
            if results:
                return await get_or_import_movie(db, int(results[0]["id"]), tmdb_client=client)
    except TMDBError:
        return None
    return None


async def resolve_show(
    db: AsyncSession,
    ids: TraktIds,
    tmdb: TMDBClient | None = None,
) -> Show | None:
    if ids.trakt is not None:
        res = await db.execute(select(Show).where(Show.id == ids.trakt))
        s = res.scalar_one_or_none()
        if s is not None:
            return s
    if ids.imdb:
        res = await db.execute(select(Show).where(Show.imdb_id == ids.imdb))
        s = res.scalar_one_or_none()
        if s is not None:
            return s
    if ids.tmdb is not None:
        res = await db.execute(select(Show).where(Show.tmdb_id == ids.tmdb))
        s = res.scalar_one_or_none()
        if s is not None:
            return s
    if ids.tvdb is not None:
        res = await db.execute(select(Show).where(Show.tvdb_id == ids.tvdb))
        s = res.scalar_one_or_none()
        if s is not None:
            return s
    if ids.slug:
        res = await db.execute(select(Show).where(Show.slug == ids.slug))
        s = res.scalar_one_or_none()
        if s is not None:
            return s

    client = tmdb or TMDBClient()
    if not client.is_configured:
        return None
    try:
        if ids.tmdb is not None:
            return await get_or_import_show(db, ids.tmdb, tmdb_client=client)
        if ids.imdb:
            found = await client.find_by_external_id(ids.imdb, "imdb_id")
            results = found.get("tv_results") or []
            if results:
                return await get_or_import_show(db, int(results[0]["id"]), tmdb_client=client)
        if ids.tvdb is not None:
            found = await client.find_by_external_id(ids.tvdb, "tvdb_id")
            results = found.get("tv_results") or []
            if results:
                return await get_or_import_show(db, int(results[0]["id"]), tmdb_client=client)
    except TMDBError:
        return None
    return None


async def resolve_episode(
    db: AsyncSession,
    ids: TraktIds | None = None,
    tmdb: TMDBClient | None = None,
    *,
    show: Show | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
) -> Episode | None:
    if ids is not None:
        if ids.trakt is not None:
            res = await db.execute(select(Episode).where(Episode.id == ids.trakt))
            ep = res.scalar_one_or_none()
            if ep is not None:
                return ep
        if ids.imdb:
            res = await db.execute(select(Episode).where(Episode.imdb_id == ids.imdb))
            ep = res.scalar_one_or_none()
            if ep is not None:
                return ep
        if ids.tmdb is not None:
            res = await db.execute(select(Episode).where(Episode.tmdb_episode_id == ids.tmdb))
            ep = res.scalar_one_or_none()
            if ep is not None:
                return ep
        if ids.tvdb is not None:
            res = await db.execute(select(Episode).where(Episode.tvdb_id == ids.tvdb))
            ep = res.scalar_one_or_none()
            if ep is not None:
                return ep

    if show is not None and season_number is not None and episode_number is not None:
        res = await db.execute(
            select(Episode).where(
                Episode.show_id == show.id,
                Episode.season_number == season_number,
                Episode.episode_number == episode_number,
            )
        )
        ep = res.scalar_one_or_none()
        if ep is not None:
            return ep

    client = tmdb or TMDBClient()
    if client.is_configured and ids is not None:
        try:
            ext_id = ids.imdb or (str(ids.tvdb) if ids.tvdb is not None else None)
            ext_src = "imdb_id" if ids.imdb else ("tvdb_id" if ids.tvdb is not None else None)
            if ext_id and ext_src:
                found = await client.find_by_external_id(ext_id, ext_src)
                ep_results = found.get("tv_episode_results") or []
                if ep_results:
                    ep_info = ep_results[0]
                    imported_show = await get_or_import_show(
                        db, int(ep_info["show_id"]), tmdb_client=client
                    )
                    res = await db.execute(
                        select(Episode).where(
                            Episode.show_id == imported_show.id,
                            Episode.season_number == int(ep_info["season_number"]),
                            Episode.episode_number == int(ep_info["episode_number"]),
                        )
                    )
                    return res.scalar_one_or_none()
        except TMDBError:
            return None
    return None


async def resolve_movie_by_path_id(
    db: AsyncSession, id_or_slug: str, tmdb: TMDBClient | None = None
) -> Movie | None:
    if id_or_slug.isdigit():
        return await resolve_movie(db, TraktIds(trakt=int(id_or_slug)), tmdb=tmdb)
    if id_or_slug.startswith("tt"):
        return await resolve_movie(db, TraktIds(imdb=id_or_slug), tmdb=tmdb)
    return await resolve_movie(db, TraktIds(slug=id_or_slug), tmdb=tmdb)


async def resolve_show_by_path_id(
    db: AsyncSession, id_or_slug: str, tmdb: TMDBClient | None = None
) -> Show | None:
    if id_or_slug.isdigit():
        return await resolve_show(db, TraktIds(trakt=int(id_or_slug)), tmdb=tmdb)
    if id_or_slug.startswith("tt"):
        return await resolve_show(db, TraktIds(imdb=id_or_slug), tmdb=tmdb)
    return await resolve_show(db, TraktIds(slug=id_or_slug), tmdb=tmdb)
