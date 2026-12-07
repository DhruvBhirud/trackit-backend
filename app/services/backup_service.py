import asyncio
import csv
import io
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.models import (
    Episode,
    Movie,
    PlaybackProgress,
    Rating,
    Season,
    Show,
    WatchHistory,
    WatchlistItem,
    utcnow,
)
from app.services.auth_service import ensure_utc
from app.services.catalog_service import (
    get_or_import_movie,
    get_or_import_show,
    upsert_movie_from_tmdb_data,
    upsert_show_from_tmdb_data,
)
from app.services.tmdb_client import TMDBClient, TMDBError
from app.services.tracking_service import HistoryService, touch_activity, upsert_playback_progress


def parse_bool(val: str | None) -> bool:
    return str(val or "").strip().lower() in ("true", "1", "yes")


def parse_int(val: str | None) -> int | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def parse_tvtime_datetime(val: str | None) -> datetime | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)
        if "T" in s:
            dt = datetime.fromisoformat(s)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        if " " in s:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
            return dt.replace(tzinfo=UTC)
        d = date.fromisoformat(s[:10])
        return datetime(d.year, d.month, d.day, tzinfo=UTC)
    except ValueError:
        return None


def _fmt_iso_z(dt: datetime | None) -> str:
    if dt is None:
        return ""
    u = ensure_utc(dt) or utcnow()
    return u.strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_tvtime_csvs(
    uploads: list[tuple[str, bytes]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    movie_rows: list[dict[str, str]] = []
    episode_rows: list[dict[str, str]] = []

    def _consume_csv(raw_bytes: bytes) -> None:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        headers = {h.strip() for h in (reader.fieldnames or []) if h}
        if "series_tvdb_id" in headers or ("season" in headers and "episode" in headers):
            for row in reader:
                episode_rows.append({k.strip(): (v or "").strip() for k, v in row.items() if k})
        elif "is_watched" in headers and "title" in headers:
            for row in reader:
                movie_rows.append({k.strip(): (v or "").strip() for k, v in row.items() if k})
        else:
            raise ValueError(f"Unrecognized CSV format with headers: {sorted(headers)}")

    for filename, content in uploads:
        lower = filename.lower()
        if lower.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                for member in zf.namelist():
                    if member.lower().endswith(".csv") and not member.startswith("__MACOSX"):
                        _consume_csv(zf.read(member))
        elif lower.endswith(".csv"):
            _consume_csv(content)
        else:
            raise ValueError(f"Unsupported file type: {filename}")

    return movie_rows, episode_rows


@dataclass
class BackupJobStatus:
    job_id: str
    user_id: int
    kind: str
    status: str = "queued"  # queued | running | completed | failed
    total_movies: int = 0
    processed_movies: int = 0
    imported_movies: int = 0
    watchlisted_movies: int = 0
    total_shows: int = 0
    processed_shows: int = 0
    total_episodes: int = 0
    imported_episodes: int = 0
    watchlisted_shows: int = 0
    skipped_duplicates: int = 0
    not_found: list[str] = field(default_factory=list)
    error: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        total_units = self.total_movies + self.total_shows
        done_units = self.processed_movies + self.processed_shows
        percent = round((done_units / total_units) * 100.0, 1) if total_units > 0 else 100.0
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "percent": 100.0 if self.status == "completed" else percent,
            "total_movies": self.total_movies,
            "processed_movies": self.processed_movies,
            "imported_movies": self.imported_movies,
            "watchlisted_movies": self.watchlisted_movies,
            "total_shows": self.total_shows,
            "processed_shows": self.processed_shows,
            "total_episodes": self.total_episodes,
            "imported_episodes": self.imported_episodes,
            "watchlisted_shows": self.watchlisted_shows,
            "skipped_duplicates": self.skipped_duplicates,
            "not_found": self.not_found[:100],
            "not_found_count": len(self.not_found),
            "error": self.error,
            "created_at": _fmt_iso_z(self.created_at),
            "finished_at": _fmt_iso_z(self.finished_at) if self.finished_at else None,
        }


_jobs: dict[str, BackupJobStatus] = {}


def get_job(job_id: str, user_id: int) -> BackupJobStatus | None:
    job = _jobs.get(job_id)
    if job is None or job.user_id != user_id:
        return None
    return job


def list_user_jobs(user_id: int) -> list[BackupJobStatus]:
    return sorted(
        [j for j in _jobs.values() if j.user_id == user_id],
        key=lambda j: j.created_at,
        reverse=True,
    )[:10]


async def _find_movie_tmdb_payload(
    tmdb: TMDBClient, *, imdb_id: str | None, title: str, year: int | None
) -> dict[str, Any] | None:
    if not tmdb.is_configured:
        return None
    tmdb_id: int | None = None
    if imdb_id:
        try:
            found = await tmdb.find_by_external_id(imdb_id, "imdb_id")
            results = found.get("movie_results") or []
            if results:
                tmdb_id = int(results[0]["id"])
        except TMDBError:
            tmdb_id = None

    if tmdb_id is None and title:
        try:
            search = await tmdb.search_movies(title)
            candidates = search.get("results") or []
            if candidates:
                matched = None
                if year is not None:
                    for c in candidates:
                        rd = str(c.get("release_date") or "")
                        if len(rd) >= 4 and rd[:4].isdigit() and abs(int(rd[:4]) - year) <= 1:
                            matched = c
                            break
                chosen = matched or candidates[0]
                tmdb_id = int(chosen["id"])
        except TMDBError:
            tmdb_id = None

    if tmdb_id is None:
        return None
    try:
        return await tmdb.get_movie(tmdb_id)
    except TMDBError:
        return None


async def _find_show_tmdb_payload(
    tmdb: TMDBClient, *, tvdb_id: int | None, imdb_id: str | None, title: str
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    if not tmdb.is_configured:
        return None
    tmdb_id: int | None = None
    if tvdb_id is not None:
        try:
            found = await tmdb.find_by_external_id(tvdb_id, "tvdb_id")
            results = found.get("tv_results") or []
            if results:
                tmdb_id = int(results[0]["id"])
        except TMDBError:
            tmdb_id = None

    if tmdb_id is None and imdb_id:
        try:
            found = await tmdb.find_by_external_id(imdb_id, "imdb_id")
            results = found.get("tv_results") or []
            if results:
                tmdb_id = int(results[0]["id"])
        except TMDBError:
            tmdb_id = None

    if tmdb_id is None and title:
        try:
            search = await tmdb.search_shows(title)
            candidates = search.get("results") or []
            if candidates:
                tmdb_id = int(candidates[0]["id"])
        except TMDBError:
            tmdb_id = None

    if tmdb_id is None:
        return None
    try:
        show_data = await tmdb.get_show(tmdb_id)
        season_nums = [
            int(s["season_number"])
            for s in show_data.get("seasons", [])
            if s.get("season_number") is not None
        ]
        seasons_payload: list[dict[str, Any]] = []
        if season_nums:
            fetched = await asyncio.gather(
                *(tmdb.get_season(tmdb_id, s_num) for s_num in season_nums),
                return_exceptions=True,
            )
            for item in fetched:
                if isinstance(item, dict):
                    seasons_payload.append(item)
        return show_data, seasons_payload
    except TMDBError:
        return None


async def run_tvtime_import(
    db: AsyncSession,
    *,
    user_id: int,
    movie_rows: list[dict[str, str]],
    episode_rows: list[dict[str, str]],
    tmdb: TMDBClient,
    skip_duplicates: bool = True,
    job: BackupJobStatus | None = None,
) -> BackupJobStatus:
    if job is None:
        job = BackupJobStatus(
            job_id=uuid.uuid4().hex,
            user_id=user_id,
            kind="tvtime_csv",
        )
    job.status = "running"

    # Group episode rows by distinct show
    show_groups: dict[tuple[int | None, str | None, str], list[dict[str, str]]] = {}
    for row in episode_rows:
        s_tvdb = parse_int(row.get("series_tvdb_id"))
        s_imdb = row.get("series_imdb_id") or None
        s_title = row.get("title") or ""
        show_groups.setdefault((s_tvdb, s_imdb, s_title), []).append(row)

    job.total_movies = len(movie_rows)
    job.total_shows = len(show_groups)
    job.total_episodes = sum(
        1 for row in episode_rows if parse_bool(row.get("is_watched"))
    )

    svc = HistoryService(db, user_id)
    sem = asyncio.Semaphore(6)

    # 1) Process Movies in batches of 15
    for start in range(0, len(movie_rows), 15):
        batch = movie_rows[start : start + 15]
        resolved_local: list[Movie | None] = []
        missing_indices: list[int] = []

        for idx, row in enumerate(batch):
            imdb_id = row.get("imdb_id") or None
            tvdb_id = parse_int(row.get("tvdb_id"))
            title = row.get("title") or ""
            year = parse_int(row.get("year"))

            movie: Movie | None = None
            if imdb_id:
                movie = (
                    await db.execute(select(Movie).where(Movie.imdb_id == imdb_id))
                ).scalar_one_or_none()
            if movie is None and tvdb_id is not None:
                movie = (
                    await db.execute(select(Movie).where(Movie.tvdb_id == tvdb_id))
                ).scalar_one_or_none()
            if movie is None and title:
                stmt = select(Movie).where(func.lower(Movie.title) == title.lower())
                if year is not None:
                    stmt = stmt.where(Movie.year == year)
                movie = (await db.execute(stmt)).scalar_one_or_none()

            resolved_local.append(movie)
            if movie is None:
                missing_indices.append(idx)

        async def _fetch_movie(row_data: dict[str, str]) -> dict[str, Any] | None:
            async with sem:
                return await _find_movie_tmdb_payload(
                    tmdb,
                    imdb_id=row_data.get("imdb_id") or None,
                    title=row_data.get("title") or "",
                    year=parse_int(row_data.get("year")),
                )

        if missing_indices and tmdb.is_configured:
            fetched = await asyncio.gather(
                *[_fetch_movie(batch[idx]) for idx in missing_indices]
            )
            for idx, payload in zip(missing_indices, fetched, strict=True):
                if payload is not None:
                    resolved_local[idx] = await upsert_movie_from_tmdb_data(db, payload)

        max_rank = int(
            (
                await db.execute(
                    select(func.coalesce(func.max(WatchlistItem.rank), 0)).where(
                        WatchlistItem.user_id == user_id
                    )
                )
            ).scalar_one()
            or 0
        )

        for row, movie in zip(batch, resolved_local, strict=True):
            job.processed_movies += 1
            if movie is None:
                label = row.get("title") or row.get("imdb_id") or row.get("tvdb_id") or "movie"
                job.not_found.append(f"Movie: {label}")
                continue

            tvdb_id = parse_int(row.get("tvdb_id"))
            if tvdb_id is not None and movie.tvdb_id is None:
                conflict = (
                    await db.execute(select(Movie.id).where(Movie.tvdb_id == tvdb_id))
                ).scalar_one_or_none()
                if conflict is None:
                    movie.tvdb_id = tvdb_id

            if parse_bool(row.get("is_watched")):
                rewatches = max(0, parse_int(row.get("rewatch_count")) or 0)
                target_plays = 1 + rewatches
                watched_dt = (
                    parse_tvtime_datetime(row.get("watched_at"))
                    or parse_tvtime_datetime(row.get("created_at"))
                    or utcnow()
                )
                existing_plays = 0
                if skip_duplicates:
                    existing_plays = int(
                        (
                            await db.execute(
                                select(func.count(WatchHistory.id)).where(
                                    WatchHistory.user_id == user_id,
                                    WatchHistory.item_type == "movie",
                                    WatchHistory.movie_id == movie.id,
                                )
                            )
                        ).scalar_one()
                        or 0
                    )
                to_add = max(0, target_plays - existing_plays)
                if to_add == 0:
                    job.skipped_duplicates += 1
                else:
                    for _ in range(to_add):
                        await svc.add_movie(movie, watched_dt)
                        job.imported_movies += 1
            else:
                already_wl = (
                    await db.execute(
                        select(WatchlistItem.id).where(
                            WatchlistItem.user_id == user_id,
                            WatchlistItem.item_type == "movie",
                            WatchlistItem.movie_id == movie.id,
                        )
                    )
                ).scalar_one_or_none()
                already_watched = (
                    await db.execute(
                        select(WatchHistory.id).where(
                            WatchHistory.user_id == user_id,
                            WatchHistory.item_type == "movie",
                            WatchHistory.movie_id == movie.id,
                        )
                    )
                ).first()
                if already_wl is None and already_watched is None:
                    max_rank += 1
                    db.add(
                        WatchlistItem(
                            user_id=user_id,
                            item_type="movie",
                            movie_id=movie.id,
                            rank=max_rank,
                            listed_at=parse_tvtime_datetime(row.get("created_at")) or utcnow(),
                        )
                    )
                    await touch_activity(db, user_id, "movies_watchlisted_at")
                    job.watchlisted_movies += 1
                else:
                    job.skipped_duplicates += 1

        await db.commit()

    # 2) Process Shows in batches of 10
    show_entries = list(show_groups.items())
    for start in range(0, len(show_entries), 10):
        batch = show_entries[start : start + 10]
        resolved_shows: list[Show | None] = []
        missing_show_indices: list[int] = []

        for idx, ((s_tvdb, s_imdb, s_title), _) in enumerate(batch):
            show: Show | None = None
            if s_tvdb is not None:
                show = (
                    await db.execute(
                        select(Show)
                        .options(selectinload(Show.seasons).selectinload(Season.episodes))
                        .where(Show.tvdb_id == s_tvdb)
                    )
                ).scalar_one_or_none()
            if show is None and s_imdb:
                show = (
                    await db.execute(
                        select(Show)
                        .options(selectinload(Show.seasons).selectinload(Season.episodes))
                        .where(Show.imdb_id == s_imdb)
                    )
                ).scalar_one_or_none()
            if show is None and s_title:
                show = (
                    await db.execute(
                        select(Show)
                        .options(selectinload(Show.seasons).selectinload(Season.episodes))
                        .where(func.lower(Show.name) == s_title.lower())
                    )
                ).scalar_one_or_none()

            resolved_shows.append(show)
            if show is None:
                missing_show_indices.append(idx)

        async def _fetch_show(key: tuple[int | None, str | None, str]):
            s_tvdb, s_imdb, s_title = key
            async with sem:
                return await _find_show_tmdb_payload(
                    tmdb, tvdb_id=s_tvdb, imdb_id=s_imdb, title=s_title
                )

        if missing_show_indices and tmdb.is_configured:
            fetched_shows = await asyncio.gather(
                *[_fetch_show(batch[idx][0]) for idx in missing_show_indices]
            )
            for idx, payload in zip(missing_show_indices, fetched_shows, strict=True):
                if payload is not None:
                    show_data, seasons_payload = payload
                    resolved_shows[idx] = await upsert_show_from_tmdb_data(
                        db, show_data, seasons_payload
                    )

        for (s_tvdb, s_imdb, s_title), rows in batch:
            idx = batch.index(((s_tvdb, s_imdb, s_title), rows))
            show = resolved_shows[idx]
            job.processed_shows += 1

            if show is None:
                job.not_found.append(f"Show: {s_title or s_tvdb or s_imdb or 'unknown'}")
                continue

            if s_tvdb is not None and show.tvdb_id is None:
                conflict = (
                    await db.execute(select(Show.id).where(Show.tvdb_id == s_tvdb))
                ).scalar_one_or_none()
                if conflict is None:
                    show.tvdb_id = s_tvdb
            if s_imdb and show.imdb_id is None:
                conflict_imdb = (
                    await db.execute(select(Show.id).where(Show.imdb_id == s_imdb))
                ).scalar_one_or_none()
                if conflict_imdb is None:
                    show.imdb_id = s_imdb

            ep_res = await db.execute(select(Episode).where(Episode.show_id == show.id))
            all_eps = list(ep_res.scalars().all())
            ep_by_key = {(e.season_number, e.episode_number): e for e in all_eps}
            ep_by_tvdb = {e.tvdb_id: e for e in all_eps if e.tvdb_id is not None}

            existing_counts: dict[int, int] = {}
            if skip_duplicates and all_eps:
                cnt_res = await db.execute(
                    select(WatchHistory.episode_id, func.count(WatchHistory.id))
                    .where(
                        WatchHistory.user_id == user_id,
                        WatchHistory.item_type == "episode",
                        WatchHistory.episode_id.in_([e.id for e in all_eps]),
                    )
                    .group_by(WatchHistory.episode_id)
                )
                existing_counts = {r[0]: int(r[1]) for r in cnt_res.all() if r[0] is not None}

            watched_rows = [r for r in rows if parse_bool(r.get("is_watched"))]
            if not watched_rows:
                # Followed / plan-to-watch show with no watched episodes
                already_wl = (
                    await db.execute(
                        select(WatchlistItem.id).where(
                            WatchlistItem.user_id == user_id,
                            WatchlistItem.item_type == "show",
                            WatchlistItem.show_id == show.id,
                        )
                    )
                ).scalar_one_or_none()
                if already_wl is None:
                    max_rank = int(
                        (
                            await db.execute(
                                select(func.coalesce(func.max(WatchlistItem.rank), 0)).where(
                                    WatchlistItem.user_id == user_id
                                )
                            )
                        ).scalar_one()
                        or 0
                    )
                    db.add(
                        WatchlistItem(
                            user_id=user_id,
                            item_type="show",
                            show_id=show.id,
                            rank=max_rank + 1,
                            listed_at=utcnow(),
                        )
                    )
                    await touch_activity(db, user_id, "shows_watchlisted_at")
                    job.watchlisted_shows += 1
                continue

            show_batch: list[tuple[Episode, datetime]] = []
            for r in watched_rows:
                s_num = parse_int(r.get("season"))
                e_num = parse_int(r.get("episode"))
                ep_tvdb = parse_int(r.get("tvdb_id"))
                ep: Episode | None = None
                if s_num is not None and e_num is not None:
                    ep = ep_by_key.get((s_num, e_num))
                if ep is None and ep_tvdb is not None:
                    ep = ep_by_tvdb.get(ep_tvdb)
                if ep is None:
                    job.not_found.append(
                        f"Episode: {show.name} S{s_num or '?'}E{e_num or '?'}"
                    )
                    continue

                if ep_tvdb is not None and ep.tvdb_id is None:
                    ep.tvdb_id = ep_tvdb

                rewatches = max(0, parse_int(r.get("rewatch_count")) or 0)
                target_plays = 1 + rewatches
                already = existing_counts.get(ep.id, 0) if skip_duplicates else 0
                to_add = max(0, target_plays - already)
                if to_add == 0:
                    job.skipped_duplicates += 1
                    continue
                watched_dt = parse_tvtime_datetime(r.get("watched_at")) or utcnow()
                for _ in range(to_add):
                    show_batch.append((ep, watched_dt))
                job.imported_episodes += to_add
                existing_counts[ep.id] = existing_counts.get(ep.id, 0) + to_add

            if show_batch:
                await svc.add_episodes_bulk(show_batch, recompute_show_ids={show.id})

        await db.commit()

    job.status = "completed"
    job.finished_at = utcnow()
    return job


def start_tvtime_import_job(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    movie_rows: list[dict[str, str]],
    episode_rows: list[dict[str, str]],
    tmdb: TMDBClient,
    skip_duplicates: bool = True,
) -> BackupJobStatus:
    job = BackupJobStatus(
        job_id=uuid.uuid4().hex,
        user_id=user_id,
        kind="tvtime_csv",
        total_movies=len(movie_rows),
        total_episodes=sum(1 for r in episode_rows if parse_bool(r.get("is_watched"))),
    )
    _jobs[job.job_id] = job

    async def _runner() -> None:
        try:
            async with session_factory() as db:
                await run_tvtime_import(
                    db,
                    user_id=user_id,
                    movie_rows=movie_rows,
                    episode_rows=episode_rows,
                    tmdb=tmdb,
                    skip_duplicates=skip_duplicates,
                    job=job,
                )
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)
            job.finished_at = utcnow()

    asyncio.create_task(_runner())
    return job


async def export_json_backup(db: AsyncSession, user_id: int) -> dict[str, Any]:
    hist_rows = (
        await db.execute(
            select(WatchHistory)
            .options(
                selectinload(WatchHistory.movie),
                selectinload(WatchHistory.episode).selectinload(Episode.show),
            )
            .where(WatchHistory.user_id == user_id)
            .order_by(WatchHistory.watched_at.asc())
        )
    ).scalars().all()

    wl_rows = (
        await db.execute(
            select(WatchlistItem)
            .options(
                selectinload(WatchlistItem.movie),
                selectinload(WatchlistItem.show),
            )
            .where(WatchlistItem.user_id == user_id)
        )
    ).scalars().all()

    rating_rows = (
        await db.execute(
            select(Rating)
            .options(
                selectinload(Rating.movie),
                selectinload(Rating.show),
                selectinload(Rating.episode).selectinload(Episode.show),
            )
            .where(Rating.user_id == user_id)
        )
    ).scalars().all()

    pb_rows = (
        await db.execute(
            select(PlaybackProgress)
            .options(
                selectinload(PlaybackProgress.movie),
                selectinload(PlaybackProgress.episode).selectinload(Episode.show),
            )
            .where(PlaybackProgress.user_id == user_id)
        )
    ).scalars().all()

    def _movie_ids(m: Movie) -> dict[str, Any]:
        return {"tmdb": m.tmdb_id, "imdb": m.imdb_id, "tvdb": m.tvdb_id, "title": m.title}

    def _show_ids(s: Show) -> dict[str, Any]:
        return {"tmdb": s.tmdb_id, "imdb": s.imdb_id, "tvdb": s.tvdb_id, "name": s.name}

    return {
        "format": "trackit-backup-v1",
        "exported_at": _fmt_iso_z(utcnow()),
        "history": [
            {
                "item_type": h.item_type,
                "watched_at": _fmt_iso_z(h.watched_at),
                "action": h.action,
                "movie": _movie_ids(h.movie) if h.movie else None,
                "show": _show_ids(h.episode.show) if h.episode and h.episode.show else None,
                "episode": (
                    {
                        "season": h.episode.season_number,
                        "number": h.episode.episode_number,
                        "tmdb": h.episode.tmdb_episode_id,
                    }
                    if h.episode
                    else None
                ),
            }
            for h in hist_rows
        ],
        "watchlist": [
            {
                "item_type": w.item_type,
                "listed_at": _fmt_iso_z(w.listed_at),
                "notes": w.notes,
                "movie": _movie_ids(w.movie) if w.movie else None,
                "show": _show_ids(w.show) if w.show else None,
            }
            for w in wl_rows
        ],
        "ratings": [
            {
                "item_type": r.item_type,
                "rating": r.rating,
                "rated_at": _fmt_iso_z(r.rated_at),
                "movie": _movie_ids(r.movie) if r.movie else None,
                "show": _show_ids(r.show) if r.show else None,
                "episode": (
                    {
                        "season": r.episode.season_number,
                        "number": r.episode.episode_number,
                        "show": _show_ids(r.episode.show) if r.episode.show else None,
                    }
                    if r.episode
                    else None
                ),
            }
            for r in rating_rows
        ],
        "playback": [
            {
                "item_type": p.item_type,
                "progress": p.progress,
                "paused_at": _fmt_iso_z(p.paused_at),
                "movie": _movie_ids(p.movie) if p.movie else None,
                "show": _show_ids(p.episode.show) if p.episode and p.episode.show else None,
                "episode": (
                    {
                        "season": p.episode.season_number,
                        "number": p.episode.episode_number,
                    }
                    if p.episode
                    else None
                ),
            }
            for p in pb_rows
        ],
    }


async def import_json_backup(
    db: AsyncSession,
    *,
    user_id: int,
    payload: dict[str, Any],
    tmdb: TMDBClient,
) -> dict[str, int]:
    if payload.get("format") != "trackit-backup-v1":
        raise ValueError("Unsupported JSON backup format")

    svc = HistoryService(db, user_id)
    movie_cache: dict[int, Movie] = {}
    show_cache: dict[int, Show] = {}

    async def _get_movie(meta: dict[str, Any] | None) -> Movie | None:
        if not meta or not meta.get("tmdb"):
            return None
        tid = int(meta["tmdb"])
        if tid in movie_cache:
            return movie_cache[tid]
        try:
            m = await get_or_import_movie(db, tid, tmdb_client=tmdb)
            movie_cache[tid] = m
            return m
        except TMDBError:
            return None

    async def _get_show(meta: dict[str, Any] | None) -> Show | None:
        if not meta or not meta.get("tmdb"):
            return None
        tid = int(meta["tmdb"])
        if tid in show_cache:
            return show_cache[tid]
        try:
            s = await get_or_import_show(db, tid, tmdb_client=tmdb)
            show_cache[tid] = s
            return s
        except TMDBError:
            return None

    counts = {"history": 0, "watchlist": 0, "ratings": 0, "playback": 0}
    affected_shows: set[int] = set()

    for h in payload.get("history", []):
        dt = parse_tvtime_datetime(h.get("watched_at")) or utcnow()
        if h.get("item_type") == "movie":
            m = await _get_movie(h.get("movie"))
            if m:
                await svc.add_movie(m, dt, action=h.get("action") or "watch")
                counts["history"] += 1
        elif h.get("item_type") == "episode":
            show = await _get_show(h.get("show"))
            ep_meta = h.get("episode") or {}
            if show and ep_meta.get("season") is not None and ep_meta.get("number") is not None:
                ep = (
                    await db.execute(
                        select(Episode).where(
                            Episode.show_id == show.id,
                            Episode.season_number == int(ep_meta["season"]),
                            Episode.episode_number == int(ep_meta["number"]),
                        )
                    )
                ).scalar_one_or_none()
                if ep:
                    await svc.add_episode(
                        ep, dt, action=h.get("action") or "watch", recompute=False
                    )
                    affected_shows.add(show.id)
                    counts["history"] += 1

    for sid in affected_shows:
        await svc.recompute_show_progress(sid)

    for w in payload.get("watchlist", []):
        if w.get("item_type") == "movie":
            m = await _get_movie(w.get("movie"))
            if m:
                exists = (
                    await db.execute(
                        select(WatchlistItem.id).where(
                            WatchlistItem.user_id == user_id,
                            WatchlistItem.item_type == "movie",
                            WatchlistItem.movie_id == m.id,
                        )
                    )
                ).scalar_one_or_none()
                if exists is None:
                    db.add(
                        WatchlistItem(
                            user_id=user_id,
                            item_type="movie",
                            movie_id=m.id,
                            listed_at=parse_tvtime_datetime(w.get("listed_at")) or utcnow(),
                            notes=w.get("notes"),
                        )
                    )
                    counts["watchlist"] += 1
        elif w.get("item_type") == "show":
            s = await _get_show(w.get("show"))
            if s:
                exists = (
                    await db.execute(
                        select(WatchlistItem.id).where(
                            WatchlistItem.user_id == user_id,
                            WatchlistItem.item_type == "show",
                            WatchlistItem.show_id == s.id,
                        )
                    )
                ).scalar_one_or_none()
                if exists is None:
                    db.add(
                        WatchlistItem(
                            user_id=user_id,
                            item_type="show",
                            show_id=s.id,
                            listed_at=parse_tvtime_datetime(w.get("listed_at")) or utcnow(),
                            notes=w.get("notes"),
                        )
                    )
                    counts["watchlist"] += 1

    for r in payload.get("ratings", []):
        val = int(r.get("rating") or 0)
        if not 1 <= val <= 10:
            continue
        dt = parse_tvtime_datetime(r.get("rated_at")) or utcnow()
        if r.get("item_type") == "movie":
            m = await _get_movie(r.get("movie"))
            if m:
                existing = (
                    await db.execute(
                        select(Rating).where(
                            Rating.user_id == user_id,
                            Rating.item_type == "movie",
                            Rating.movie_id == m.id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        Rating(
                            user_id=user_id,
                            item_type="movie",
                            movie_id=m.id,
                            rating=val,
                            rated_at=dt,
                        )
                    )
                else:
                    existing.rating = val
                    existing.rated_at = dt
                counts["ratings"] += 1
        elif r.get("item_type") == "show":
            s = await _get_show(r.get("show"))
            if s:
                existing = (
                    await db.execute(
                        select(Rating).where(
                            Rating.user_id == user_id,
                            Rating.item_type == "show",
                            Rating.show_id == s.id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        Rating(
                            user_id=user_id,
                            item_type="show",
                            show_id=s.id,
                            rating=val,
                            rated_at=dt,
                        )
                    )
                else:
                    existing.rating = val
                    existing.rated_at = dt
                counts["ratings"] += 1

    for p in payload.get("playback", []):
        prog = float(p.get("progress") or 0.0)
        if p.get("item_type") == "movie":
            m = await _get_movie(p.get("movie"))
            if m:
                await upsert_playback_progress(
                    db, user_id=user_id, item_type="movie", progress=prog, movie_id=m.id
                )
                counts["playback"] += 1
        elif p.get("item_type") == "episode":
            show = await _get_show(p.get("show"))
            ep_meta = p.get("episode") or {}
            if show and ep_meta.get("season") is not None and ep_meta.get("number") is not None:
                ep = (
                    await db.execute(
                        select(Episode).where(
                            Episode.show_id == show.id,
                            Episode.season_number == int(ep_meta["season"]),
                            Episode.episode_number == int(ep_meta["number"]),
                        )
                    )
                ).scalar_one_or_none()
                if ep:
                    await upsert_playback_progress(
                        db,
                        user_id=user_id,
                        item_type="episode",
                        progress=prog,
                        episode_id=ep.id,
                    )
                    counts["playback"] += 1

    await db.commit()
    return counts
