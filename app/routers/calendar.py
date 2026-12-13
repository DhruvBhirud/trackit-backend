from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user
from app.models import (
    Episode,
    Movie,
    User,
    UserShowProgress,
    WatchHistory,
    WatchlistItem,
)
from app.schemas import (
    CalendarDayGroupOut,
    CalendarEpisodeItemOut,
    CalendarMovieItemOut,
    CalendarOut,
    EpisodeOut,
    MovieOut,
    ShowOut,
)
from app.services.auth_service import (
    create_calendar_feed_token,
    decode_calendar_feed_token,
)

router = APIRouter(prefix="/api/v1/calendar", tags=["calendar"])


def _escape_ics_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _fold_ics_line(line: str) -> str:
    # RFC 5545 folds lines >75 octets using CRLF + single leading space.
    chunks: list[str] = []
    current = ""
    for ch in line:
        if len((current + ch).encode("utf-8")) > 74:
            chunks.append(current)
            current = " " + ch
        else:
            current += ch
    if current:
        chunks.append(current)
    return "\r\n".join(chunks)


async def _fetch_calendar_groups(
    db: AsyncSession,
    user_id: int,
    start_date: date,
    days: int,
) -> tuple[date, list[CalendarDayGroupOut], int, int]:
    end_date = start_date + timedelta(days=days - 1)

    prog_rows = (
        await db.execute(
            select(UserShowProgress.show_id, UserShowProgress.hidden).where(
                UserShowProgress.user_id == user_id
            )
        )
    ).all()
    hidden_show_ids = {row.show_id for row in prog_rows if row.hidden}
    tracked_show_ids = {row.show_id for row in prog_rows if not row.hidden}

    wl_rows = (
        await db.execute(
            select(WatchlistItem.item_type, WatchlistItem.show_id, WatchlistItem.movie_id).where(
                WatchlistItem.user_id == user_id,
                WatchlistItem.item_type.in_(["show", "movie"]),
            )
        )
    ).all()
    wl_show_ids = {
        row.show_id
        for row in wl_rows
        if (
            row.item_type == "show"
            and row.show_id is not None
            and row.show_id not in hidden_show_ids
        )
    }
    wl_movie_ids = [
        row.movie_id
        for row in wl_rows
        if row.item_type == "movie" and row.movie_id is not None
    ]

    show_ids = [sid for sid in (tracked_show_ids | wl_show_ids) if sid is not None]
    episodes: list[Episode] = []
    if show_ids:
        episodes = list(
            (
                await db.execute(
                    select(Episode)
                    .options(selectinload(Episode.show))
                    .where(
                        Episode.show_id.in_(show_ids),
                        Episode.season_number > 0,
                        Episode.air_date.is_not(None),
                        Episode.air_date >= start_date,
                        Episode.air_date <= end_date,
                    )
                    .order_by(
                        Episode.air_date.asc(),
                        Episode.season_number.asc(),
                        Episode.episode_number.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )

    watched_ep_ids: set[int] = set()
    if episodes:
        ep_ids = [ep.id for ep in episodes]
        for start in range(0, len(ep_ids), 500):
            chunk = ep_ids[start : start + 500]
            watched_ep_ids.update(
                (
                    await db.execute(
                        select(WatchHistory.episode_id).where(
                            WatchHistory.user_id == user_id,
                            WatchHistory.item_type == "episode",
                            WatchHistory.episode_id.in_(chunk),
                        )
                    )
                )
                .scalars()
                .all()
            )

    movies: list[Movie] = []
    watched_movie_ids: set[int] = set()
    if wl_movie_ids:
        movies = list(
            (
                await db.execute(
                    select(Movie)
                    .where(
                        Movie.id.in_(wl_movie_ids),
                        Movie.release_date.is_not(None),
                        Movie.release_date >= start_date,
                        Movie.release_date <= end_date,
                    )
                    .order_by(Movie.release_date.asc(), Movie.title.asc())
                )
            )
            .scalars()
            .all()
        )
        if movies:
            m_ids = [m.id for m in movies]
            watched_movie_ids.update(
                (
                    await db.execute(
                        select(WatchHistory.movie_id).where(
                            WatchHistory.user_id == user_id,
                            WatchHistory.item_type == "movie",
                            WatchHistory.movie_id.in_(m_ids),
                        )
                    )
                )
                .scalars()
                .all()
            )

    grouped: dict[date, CalendarDayGroupOut] = {}
    ep_count = 0
    movie_count = 0

    for ep in episodes:
        if ep.show is None or ep.air_date is None:
            continue
        group = grouped.setdefault(ep.air_date, CalendarDayGroupOut(date=ep.air_date))
        group.episodes.append(
            CalendarEpisodeItemOut(
                air_date=ep.air_date,
                watched=ep.id in watched_ep_ids,
                show=ShowOut.model_validate(ep.show),
                episode=EpisodeOut.model_validate(ep),
            )
        )
        ep_count += 1

    for movie in movies:
        if movie.release_date is None:
            continue
        group = grouped.setdefault(movie.release_date, CalendarDayGroupOut(date=movie.release_date))
        group.movies.append(
            CalendarMovieItemOut(
                release_date=movie.release_date,
                watched=movie.id in watched_movie_ids,
                movie=MovieOut.model_validate(movie),
            )
        )
        movie_count += 1

    days_list = [grouped[d] for d in sorted(grouped.keys())]
    return end_date, days_list, ep_count, movie_count


@router.get("", response_model=CalendarOut)
async def get_personal_calendar(
    start_date: date | None = Query(default=None),
    days: int = Query(default=14, ge=1, le=60),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CalendarOut:
    """Return airing episodes for tracked/watchlisted shows and watchlisted movie releases."""
    effective_start = start_date or date.today()
    end_date, day_groups, total_episodes, total_movies = await _fetch_calendar_groups(
        db, user.id, effective_start, days
    )
    feed_token = create_calendar_feed_token(user.id)
    return CalendarOut(
        start_date=effective_start,
        end_date=end_date,
        days=days,
        total_episodes=total_episodes,
        total_movies=total_movies,
        feed_path=f"/api/v1/calendar/feed.ics?token={feed_token}",
        dates=day_groups,
    )


@router.get("/feed.ics")
async def get_calendar_ics_feed(
    token: str = Query(min_length=10),
    days_back: int = Query(default=7, ge=0, le=30),
    days_ahead: int = Query(default=60, ge=1, le=90),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Tokenized iCalendar (.ics) subscription feed for Apple Calendar / Google Calendar."""
    user_id = decode_calendar_feed_token(token)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid calendar feed token",
        )
    user = (
        await db.execute(select(User).where(User.id == user_id, User.is_active.is_(True)))
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Calendar feed user not found",
        )

    today = date.today()
    start = today - timedelta(days=days_back)
    total_days = days_back + days_ahead + 1
    _, day_groups, _, _ = await _fetch_calendar_groups(db, user.id, start, total_days)

    dtstamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//TrackIT//Personal Airing Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        _fold_ics_line(f"X-WR-CALNAME:TrackIT Airing Calendar (@{user.username})"),
    ]

    for day in day_groups:
        dt_start = day.date.strftime("%Y%m%d")
        dt_end = (day.date + timedelta(days=1)).strftime("%Y%m%d")

        for ep_item in day.episodes:
            ep = ep_item.episode
            show = ep_item.show
            code = f"S{ep.season_number:02d}E{ep.episode_number:02d}"
            summary = f"{show.name} {code}" + (f" - {ep.name}" if ep.name else "")
            desc = ep.overview or f"{show.name} ({code})"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:trackit-ep-{ep.id}@trackit",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;VALUE=DATE:{dt_start}",
                    f"DTEND;VALUE=DATE:{dt_end}",
                    _fold_ics_line(f"SUMMARY:{_escape_ics_text(summary)}"),
                    _fold_ics_line(f"DESCRIPTION:{_escape_ics_text(desc)}"),
                    "END:VEVENT",
                ]
            )

        for mov_item in day.movies:
            movie = mov_item.movie
            summary = f"{movie.title} (Movie Release)"
            desc = movie.overview or f"Watchlisted movie release: {movie.title}"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:trackit-movie-{movie.id}@trackit",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;VALUE=DATE:{dt_start}",
                    f"DTEND;VALUE=DATE:{dt_end}",
                    _fold_ics_line(f"SUMMARY:{_escape_ics_text(summary)}"),
                    _fold_ics_line(f"DESCRIPTION:{_escape_ics_text(desc)}"),
                    "END:VEVENT",
                ]
            )

    lines.append("END:VCALENDAR")
    ics_body = "\r\n".join(lines) + "\r\n"
    return Response(
        content=ics_body,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'inline; filename="trackit-calendar.ics"',
            "Cache-Control": "private, max-age=300",
        },
    )
