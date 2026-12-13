from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user, get_optional_user
from app.models import (
    Episode,
    Movie,
    Notification,
    Rating,
    Show,
    User,
    UserFollow,
    UserShowProgress,
    WatchHistory,
    WatchlistItem,
)
from app.schemas import (
    CommunityActorOut,
    CommunityFeedItemOut,
    CommunityUserSummaryOut,
    EpisodeOut,
    FollowStatusOut,
    MovieOut,
    NotificationOut,
    NotificationPageOut,
    PaginatedOut,
    PublicUserMovieOut,
    PublicUserShowOut,
    ReleaseSyncOut,
    RemoveFollowerOut,
    ShowOut,
    UnreadCountsOut,
    WatchlistItemOut,
    build_paginated,
)
from app.services.auth_service import ensure_utc
from app.services.notification_service import (
    maybe_sync_user_release_notifications,
    sync_release_notifications_for_user,
)

router = APIRouter(prefix="/api/v1/community", tags=["community"])


async def _get_active_user_by_username(db: AsyncSession, username: str) -> User:
    res = await db.execute(
        select(User).where(User.username == username.strip(), User.is_active.is_(True))
    )
    target = res.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    return target


async def _ensure_can_view_user(
    db: AsyncSession, target: User, viewer: User | None
) -> None:
    if not target.is_private:
        return
    if viewer is not None and viewer.id == target.id:
        return
    if viewer is not None:
        accepted = (
            await db.execute(
                select(UserFollow.id).where(
                    UserFollow.follower_id == viewer.id,
                    UserFollow.following_id == target.id,
                    UserFollow.status == "accepted",
                )
            )
        ).scalar_one_or_none()
        if accepted is not None:
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="This account is private. Send a follow request to view their library.",
    )


async def _build_user_summaries(
    db: AsyncSession, users: list[User], viewer: User | None
) -> list[CommunityUserSummaryOut]:
    if not users:
        return []
    user_ids = [u.id for u in users]

    followers_map = {
        row[0]: int(row[1])
        for row in (
            await db.execute(
                select(UserFollow.following_id, func.count(UserFollow.id))
                .where(
                    UserFollow.following_id.in_(user_ids),
                    UserFollow.status == "accepted",
                )
                .group_by(UserFollow.following_id)
            )
        ).all()
    }
    following_map = {
        row[0]: int(row[1])
        for row in (
            await db.execute(
                select(UserFollow.follower_id, func.count(UserFollow.id))
                .where(
                    UserFollow.follower_id.in_(user_ids),
                    UserFollow.status == "accepted",
                )
                .group_by(UserFollow.follower_id)
            )
        ).all()
    }

    is_following_set: set[int] = set()
    follow_requested_set: set[int] = set()
    follows_you_set: set[int] = set()
    incoming_request_set: set[int] = set()

    if viewer is not None:
        rel_rows = (
            await db.execute(
                select(
                    UserFollow.follower_id,
                    UserFollow.following_id,
                    UserFollow.status,
                ).where(
                    or_(
                        and_(
                            UserFollow.follower_id == viewer.id,
                            UserFollow.following_id.in_(user_ids),
                        ),
                        and_(
                            UserFollow.following_id == viewer.id,
                            UserFollow.follower_id.in_(user_ids),
                        ),
                    )
                )
            )
        ).all()
        for follower_id, following_id, st in rel_rows:
            if follower_id == viewer.id:
                if st == "accepted":
                    is_following_set.add(following_id)
                elif st == "pending":
                    follow_requested_set.add(following_id)
            if following_id == viewer.id:
                if st == "accepted":
                    follows_you_set.add(follower_id)
                elif st == "pending":
                    incoming_request_set.add(follower_id)

    visible_ids = [
        u.id
        for u in users
        if (not u.is_private)
        or (viewer is not None and u.id == viewer.id)
        or (u.id in is_following_set)
    ]

    movies_watched_map: dict[int, int] = {}
    episodes_watched_map: dict[int, int] = {}
    shows_watching_map: dict[int, int] = {}
    shows_completed_map: dict[int, int] = {}
    watchlist_map: dict[int, int] = {}

    if visible_ids:
        hist_rows = (
            await db.execute(
                select(
                    WatchHistory.user_id,
                    func.count(
                        func.distinct(
                            case((WatchHistory.item_type == "movie", WatchHistory.movie_id))
                        )
                    ).label("movies_cnt"),
                    func.coalesce(
                        func.sum(case((WatchHistory.item_type == "episode", 1), else_=0)), 0
                    ).label("episodes_cnt"),
                )
                .where(WatchHistory.user_id.in_(visible_ids))
                .group_by(WatchHistory.user_id)
            )
        ).all()
        for uid, movies_cnt, episodes_cnt in hist_rows:
            movies_watched_map[uid] = int(movies_cnt or 0)
            episodes_watched_map[uid] = int(episodes_cnt or 0)

        prog_rows = (
            await db.execute(
                select(
                    UserShowProgress.user_id,
                    UserShowProgress.status,
                    func.count(UserShowProgress.id),
                )
                .where(UserShowProgress.user_id.in_(visible_ids))
                .group_by(UserShowProgress.user_id, UserShowProgress.status)
            )
        ).all()
        for uid, st, cnt in prog_rows:
            if st == "watching":
                shows_watching_map[uid] = int(cnt)
            elif st == "completed":
                shows_completed_map[uid] = int(cnt)

        watchlist_map = {
            row[0]: int(row[1])
            for row in (
                await db.execute(
                    select(WatchlistItem.user_id, func.count(WatchlistItem.id))
                    .where(
                        WatchlistItem.user_id.in_(visible_ids),
                        WatchlistItem.item_type.in_(["movie", "show"]),
                    )
                    .group_by(WatchlistItem.user_id)
                )
            ).all()
        }

    visible_set = set(visible_ids)
    return [
        CommunityUserSummaryOut(
            id=u.id,
            username=u.username,
            display_name=u.display_name,
            created_at=u.created_at,
            is_private=u.is_private,
            can_view_library=u.id in visible_set,
            followers_count=followers_map.get(u.id, 0),
            following_count=following_map.get(u.id, 0),
            is_following=u.id in is_following_set,
            follow_requested=u.id in follow_requested_set,
            follows_you=u.id in follows_you_set,
            incoming_request_pending=u.id in incoming_request_set,
            movies_watched=movies_watched_map.get(u.id, 0),
            episodes_watched=episodes_watched_map.get(u.id, 0),
            shows_watching=shows_watching_map.get(u.id, 0),
            shows_completed=shows_completed_map.get(u.id, 0),
            watchlist_count=watchlist_map.get(u.id, 0),
        )
        for u in users
    ]


@router.get("/users", response_model=PaginatedOut[CommunityUserSummaryOut])
async def list_community_users(
    q: str | None = Query(default=None, max_length=100),
    filter_mode: str = Query(
        default="all", alias="filter", pattern=r"^(all|following|followers)$"
    ),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[CommunityUserSummaryOut]:
    if filter_mode in ("following", "followers") and viewer is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in to view your following and followers lists",
        )

    stmt = select(User).where(User.is_active.is_(True))
    count_stmt = select(func.count(User.id)).where(User.is_active.is_(True))

    if filter_mode == "following" and viewer is not None:
        subq = select(UserFollow.following_id).where(
            UserFollow.follower_id == viewer.id, UserFollow.status == "accepted"
        )
        stmt = stmt.where(User.id.in_(subq))
        count_stmt = count_stmt.where(User.id.in_(subq))
    elif filter_mode == "followers" and viewer is not None:
        subq = select(UserFollow.follower_id).where(
            UserFollow.following_id == viewer.id, UserFollow.status == "accepted"
        )
        stmt = stmt.where(User.id.in_(subq))
        count_stmt = count_stmt.where(User.id.in_(subq))

    if q and q.strip():
        like_q = f"%{q.strip()}%"
        cond = or_(User.username.ilike(like_q), User.display_name.ilike(like_q))
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = list(
        (
            await db.execute(
                stmt.order_by(User.created_at.desc(), User.id.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_user_summaries(db, rows, viewer)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/users/{username}", response_model=CommunityUserSummaryOut)
async def get_community_user(
    username: str,
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> CommunityUserSummaryOut:
    target = await _get_active_user_by_username(db, username)
    summaries = await _build_user_summaries(db, [target], viewer)
    return summaries[0]


async def _follow_counts(db: AsyncSession, target_user_id: int) -> tuple[int, int]:
    row = (
        await db.execute(
            select(
                select(func.count(UserFollow.id))
                .where(
                    UserFollow.following_id == target_user_id,
                    UserFollow.status == "accepted",
                )
                .scalar_subquery()
                .label("followers_count"),
                select(func.count(UserFollow.id))
                .where(
                    UserFollow.follower_id == target_user_id,
                    UserFollow.status == "accepted",
                )
                .scalar_subquery()
                .label("following_count"),
            )
        )
    ).one()
    return int(row.followers_count or 0), int(row.following_count or 0)


@router.post("/users/{username}/follow", response_model=FollowStatusOut)
async def follow_user(
    username: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FollowStatusOut:
    target = await _get_active_user_by_username(db, username)
    if target.id == user.id:
        raise HTTPException(status_code=400, detail="You cannot follow yourself")

    existing = (
        await db.execute(
            select(UserFollow).where(
                UserFollow.follower_id == user.id,
                UserFollow.following_id == target.id,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        desired_status = "pending" if target.is_private else "accepted"
        existing = UserFollow(
            follower_id=user.id,
            following_id=target.id,
            status=desired_status,
        )
        db.add(existing)
        notif_type = "follow_request" if target.is_private else "new_follower"
        db.add(
            Notification(
                user_id=target.id,
                actor_id=user.id,
                type=notif_type,
                is_read=False,
            )
        )
        await db.commit()

    followers_count, following_count = await _follow_counts(db, target.id)
    return FollowStatusOut(
        username=target.username,
        status=existing.status,
        following=existing.status == "accepted",
        requested=existing.status == "pending",
        followers_count=followers_count,
        following_count=following_count,
    )


@router.delete("/users/{username}/follow", response_model=FollowStatusOut)
async def unfollow_user(
    username: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FollowStatusOut:
    target = await _get_active_user_by_username(db, username)
    await db.execute(
        delete(UserFollow).where(
            UserFollow.follower_id == user.id,
            UserFollow.following_id == target.id,
        )
    )
    # If cancelling an unanswered private follow request, also clear that follow_request notice
    await db.execute(
        delete(Notification).where(
            Notification.user_id == target.id,
            Notification.actor_id == user.id,
            Notification.type == "follow_request",
        )
    )
    await db.commit()
    followers_count, following_count = await _follow_counts(db, target.id)
    return FollowStatusOut(
        username=target.username,
        status="none",
        following=False,
        requested=False,
        followers_count=followers_count,
        following_count=following_count,
    )


@router.delete("/followers/{username}", response_model=RemoveFollowerOut)
async def remove_follower(
    username: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RemoveFollowerOut:
    follower = await _get_active_user_by_username(db, username)
    res = await db.execute(
        delete(UserFollow).where(
            UserFollow.follower_id == follower.id,
            UserFollow.following_id == user.id,
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Follower not found")

    await db.execute(
        delete(Notification).where(
            Notification.user_id == user.id,
            Notification.actor_id == follower.id,
            Notification.type.in_(["new_follower", "follow_request"]),
        )
    )
    await db.commit()
    followers_count, following_count = await _follow_counts(db, user.id)
    return RemoveFollowerOut(
        username=follower.username,
        removed=True,
        followers_count=followers_count,
        following_count=following_count,
    )


@router.get("/follow-requests", response_model=PaginatedOut[CommunityUserSummaryOut])
async def list_follow_requests(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[CommunityUserSummaryOut]:
    total = int(
        (
            await db.execute(
                select(func.count(UserFollow.id))
                .join(User, UserFollow.follower_id == User.id)
                .where(
                    UserFollow.following_id == user.id,
                    UserFollow.status == "pending",
                    User.is_active.is_(True),
                )
            )
        ).scalar_one()
        or 0
    )
    rows = list(
        (
            await db.execute(
                select(User)
                .join(UserFollow, UserFollow.follower_id == User.id)
                .where(
                    UserFollow.following_id == user.id,
                    UserFollow.status == "pending",
                    User.is_active.is_(True),
                )
                .order_by(UserFollow.created_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_user_summaries(db, rows, user)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.post("/follow-requests/{username}/accept", response_model=FollowStatusOut)
async def accept_follow_request(
    username: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FollowStatusOut:
    requester = await _get_active_user_by_username(db, username)
    req_row = (
        await db.execute(
            select(UserFollow).where(
                UserFollow.follower_id == requester.id,
                UserFollow.following_id == user.id,
                UserFollow.status == "pending",
            )
        )
    ).scalar_one_or_none()
    if req_row is None:
        raise HTTPException(status_code=404, detail="Pending follow request not found")

    req_row.status = "accepted"
    # Update incoming follow_request notifications -> new_follower (read), and notify requester
    await db.execute(
        update(Notification)
        .where(
            Notification.user_id == user.id,
            Notification.actor_id == requester.id,
            Notification.type == "follow_request",
        )
        .values(type="new_follower", is_read=True)
    )
    db.add(
        Notification(
            user_id=requester.id,
            actor_id=user.id,
            type="follow_request_accepted",
            is_read=False,
        )
    )
    await db.commit()

    viewer_follows_back = (
        await db.execute(
            select(UserFollow.status).where(
                UserFollow.follower_id == user.id,
                UserFollow.following_id == requester.id,
            )
        )
    ).scalar_one_or_none()
    followers_count, following_count = await _follow_counts(db, requester.id)
    return FollowStatusOut(
        username=requester.username,
        status=viewer_follows_back or "none",
        following=viewer_follows_back == "accepted",
        requested=viewer_follows_back == "pending",
        followers_count=followers_count,
        following_count=following_count,
    )


@router.post("/follow-requests/{username}/decline", response_model=dict[str, str])
async def decline_follow_request(
    username: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    requester = await _get_active_user_by_username(db, username)
    res = await db.execute(
        delete(UserFollow).where(
            UserFollow.follower_id == requester.id,
            UserFollow.following_id == user.id,
            UserFollow.status == "pending",
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Pending follow request not found")

    await db.execute(
        delete(Notification).where(
            Notification.user_id == user.id,
            Notification.actor_id == requester.id,
            Notification.type == "follow_request",
        )
    )
    await db.commit()
    return {"status": "declined"}


async def _unread_and_pending_counts(db: AsyncSession, user_id: int) -> tuple[int, int]:
    row = (
        await db.execute(
            select(
                select(func.count(Notification.id))
                .where(
                    Notification.user_id == user_id, Notification.is_read.is_(False)
                )
                .scalar_subquery()
                .label("unread_count"),
                select(func.count(UserFollow.id))
                .join(User, UserFollow.follower_id == User.id)
                .where(
                    UserFollow.following_id == user_id,
                    UserFollow.status == "pending",
                    User.is_active.is_(True),
                )
                .scalar_subquery()
                .label("pending_count"),
            )
        )
    ).one()
    return int(row.unread_count or 0), int(row.pending_count or 0)


@router.get("/notifications/unread-count", response_model=UnreadCountsOut)
async def get_unread_counts(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UnreadCountsOut:
    await maybe_sync_user_release_notifications(db, user)
    unread_count, pending_count = await _unread_and_pending_counts(db, user.id)
    return UnreadCountsOut(
        unread_count=unread_count, pending_requests_count=pending_count
    )


@router.post("/notifications/sync-releases", response_model=ReleaseSyncOut)
async def sync_my_release_notifications(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReleaseSyncOut:
    created = await sync_release_notifications_for_user(db, user)
    unread_count, pending_count = await _unread_and_pending_counts(db, user.id)
    return ReleaseSyncOut(
        created=created,
        unread_count=unread_count,
        pending_requests_count=pending_count,
    )


@router.get("/notifications", response_model=NotificationPageOut)
async def list_notifications(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NotificationPageOut:
    if page == 1:
        await sync_release_notifications_for_user(db, user)
    total = int(
        (
            await db.execute(
                select(func.count(Notification.id)).where(Notification.user_id == user.id)
            )
        ).scalar_one()
        or 0
    )
    rows = list(
        (
            await db.execute(
                select(Notification)
                .where(Notification.user_id == user.id)
                .order_by(Notification.created_at.desc(), Notification.id.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    actor_ids = sorted({n.actor_id for n in rows if n.actor_id is not None})
    actor_summaries: dict[int, CommunityUserSummaryOut] = {}
    if actor_ids:
        actors = list(
            (
                await db.execute(
                    select(User).where(User.id.in_(actor_ids), User.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
        for summary in await _build_user_summaries(db, actors, user):
            actor_summaries[summary.id] = summary

    show_ids = sorted({n.show_id for n in rows if n.show_id is not None})
    ep_ids = sorted({n.episode_id for n in rows if n.episode_id is not None})
    movie_ids = sorted({n.movie_id for n in rows if n.movie_id is not None})

    shows_by_id: dict[int, ShowOut] = {}
    if show_ids:
        show_rows = (await db.execute(select(Show).where(Show.id.in_(show_ids)))).scalars().all()
        shows_by_id = {s.id: ShowOut.model_validate(s) for s in show_rows}

    eps_by_id: dict[int, EpisodeOut] = {}
    if ep_ids:
        ep_rows = (await db.execute(select(Episode).where(Episode.id.in_(ep_ids)))).scalars().all()
        eps_by_id = {e.id: EpisodeOut.model_validate(e) for e in ep_rows}

    movies_by_id: dict[int, MovieOut] = {}
    if movie_ids:
        movie_rows = (
            await db.execute(select(Movie).where(Movie.id.in_(movie_ids)))
        ).scalars().all()
        movies_by_id = {m.id: MovieOut.model_validate(m) for m in movie_rows}

    items = [
        NotificationOut(
            id=n.id,
            type=n.type,
            is_read=n.is_read,
            created_at=n.created_at,
            actor=actor_summaries.get(n.actor_id) if n.actor_id is not None else None,
            show=shows_by_id.get(n.show_id) if n.show_id is not None else None,
            episode=eps_by_id.get(n.episode_id) if n.episode_id is not None else None,
            movie=movies_by_id.get(n.movie_id) if n.movie_id is not None else None,
            release_date=n.release_date,
        )
        for n in rows
    ]
    unread_count, pending_count = await _unread_and_pending_counts(db, user.id)
    base = build_paginated(items, total=total, page=page, limit=limit)
    return NotificationPageOut(
        **base.model_dump(),
        unread_count=unread_count,
        pending_requests_count=pending_count,
    )


@router.post("/notifications/read", response_model=UnreadCountsOut)
async def mark_notifications_read(
    notification_id: int | None = Query(default=None, ge=1),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UnreadCountsOut:
    stmt = (
        update(Notification)
        .where(Notification.user_id == user.id, Notification.is_read.is_(False))
        .values(is_read=True)
    )
    if notification_id is not None:
        stmt = stmt.where(Notification.id == notification_id)
    await db.execute(stmt)
    await db.commit()
    unread_count, pending_count = await _unread_and_pending_counts(db, user.id)
    return UnreadCountsOut(
        unread_count=unread_count, pending_requests_count=pending_count
    )


@router.get("/users/{username}/followers", response_model=PaginatedOut[CommunityUserSummaryOut])
async def list_user_followers(
    username: str,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[CommunityUserSummaryOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    total = int(
        (
            await db.execute(
                select(func.count(UserFollow.id))
                .join(User, UserFollow.follower_id == User.id)
                .where(
                    UserFollow.following_id == target.id,
                    UserFollow.status == "accepted",
                    User.is_active.is_(True),
                )
            )
        ).scalar_one()
        or 0
    )
    rows = list(
        (
            await db.execute(
                select(User)
                .join(UserFollow, UserFollow.follower_id == User.id)
                .where(
                    UserFollow.following_id == target.id,
                    UserFollow.status == "accepted",
                    User.is_active.is_(True),
                )
                .order_by(UserFollow.created_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_user_summaries(db, rows, viewer)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/users/{username}/following", response_model=PaginatedOut[CommunityUserSummaryOut])
async def list_user_following(
    username: str,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[CommunityUserSummaryOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    total = int(
        (
            await db.execute(
                select(func.count(UserFollow.id))
                .join(User, UserFollow.following_id == User.id)
                .where(
                    UserFollow.follower_id == target.id,
                    UserFollow.status == "accepted",
                    User.is_active.is_(True),
                )
            )
        ).scalar_one()
        or 0
    )
    rows = list(
        (
            await db.execute(
                select(User)
                .join(UserFollow, UserFollow.following_id == User.id)
                .where(
                    UserFollow.follower_id == target.id,
                    UserFollow.status == "accepted",
                    User.is_active.is_(True),
                )
                .order_by(UserFollow.created_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_user_summaries(db, rows, viewer)
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/users/{username}/shows", response_model=PaginatedOut[PublicUserShowOut])
async def list_user_shows(
    username: str,
    status_filter: str | None = Query(
        default=None, alias="status", pattern=r"^(watching|completed|plan_to_watch)$"
    ),
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[PublicUserShowOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    stmt = (
        select(UserShowProgress)
        .options(selectinload(UserShowProgress.show))
        .where(UserShowProgress.user_id == target.id)
    )
    count_stmt = select(func.count(UserShowProgress.id)).where(
        UserShowProgress.user_id == target.id
    )
    if status_filter:
        stmt = stmt.where(UserShowProgress.status == status_filter)
        count_stmt = count_stmt.where(UserShowProgress.status == status_filter)
    if q and q.strip():
        like_q = f"%{q.strip()}%"
        stmt = stmt.join(Show, UserShowProgress.show_id == Show.id).where(
            Show.name.ilike(like_q)
        )
        count_stmt = count_stmt.join(Show, UserShowProgress.show_id == Show.id).where(
            Show.name.ilike(like_q)
        )

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = list(
        (
            await db.execute(
                stmt.order_by(
                    UserShowProgress.last_watched_at.desc().nulls_last(),
                    UserShowProgress.id.desc(),
                )
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    show_ids = [r.show_id for r in rows]
    ratings_map: dict[int, int] = {}
    if show_ids:
        r_rows = (
            await db.execute(
                select(Rating.show_id, Rating.rating)
                .where(
                    Rating.user_id == target.id,
                    Rating.item_type == "show",
                    Rating.show_id.in_(show_ids),
                )
                .order_by(Rating.rated_at.asc())
            )
        ).all()
        for sid, val in r_rows:
            if sid is not None:
                ratings_map[sid] = val

    items = [
        PublicUserShowOut(
            show=ShowOut.model_validate(r.show),
            episodes_watched=r.episodes_watched,
            aired_episodes=r.aired_episodes,
            progress_percent=r.progress_percent,
            status=r.status,
            last_watched_at=r.last_watched_at,
            rating=ratings_map.get(r.show_id),
        )
        for r in rows
        if r.show is not None
    ]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/users/{username}/movies", response_model=PaginatedOut[PublicUserMovieOut])
async def list_user_movies(
    username: str,
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[PublicUserMovieOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    base_where = [
        WatchHistory.user_id == target.id,
        WatchHistory.item_type == "movie",
        WatchHistory.movie_id.is_not(None),
    ]
    count_stmt = select(func.count(func.distinct(WatchHistory.movie_id))).where(*base_where)
    grouped_stmt = (
        select(
            WatchHistory.movie_id,
            func.count(WatchHistory.id).label("plays"),
            func.max(WatchHistory.watched_at).label("last_watched_at"),
        )
        .where(*base_where)
        .group_by(WatchHistory.movie_id)
        .order_by(func.max(WatchHistory.watched_at).desc())
    )
    if q and q.strip():
        like_q = f"%{q.strip()}%"
        count_stmt = count_stmt.join(Movie, WatchHistory.movie_id == Movie.id).where(
            Movie.title.ilike(like_q)
        )
        grouped_stmt = grouped_stmt.join(Movie, WatchHistory.movie_id == Movie.id).where(
            Movie.title.ilike(like_q)
        )

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = (await db.execute(grouped_stmt.offset((page - 1) * limit).limit(limit))).all()
    movie_ids = [r.movie_id for r in rows if r.movie_id is not None]
    if not movie_ids:
        return build_paginated([], total=total, page=page, limit=limit)

    movies_by_id = {
        m.id: m
        for m in (await db.execute(select(Movie).where(Movie.id.in_(movie_ids)))).scalars().all()
    }
    ratings_map: dict[int, int] = {}
    r_rows = (
        await db.execute(
            select(Rating.movie_id, Rating.rating)
            .where(
                Rating.user_id == target.id,
                Rating.item_type == "movie",
                Rating.movie_id.in_(movie_ids),
            )
            .order_by(Rating.rated_at.asc())
        )
    ).all()
    for mid, val in r_rows:
        if mid is not None:
            ratings_map[mid] = val

    items = [
        PublicUserMovieOut(
            movie=MovieOut.model_validate(movies_by_id[r.movie_id]),
            plays=int(r.plays),
            last_watched_at=r.last_watched_at,
            rating=ratings_map.get(r.movie_id),
        )
        for r in rows
        if r.movie_id in movies_by_id
    ]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/users/{username}/watchlist", response_model=PaginatedOut[WatchlistItemOut])
async def list_user_watchlist(
    username: str,
    item_type: str | None = Query(default=None, pattern=r"^(movie|show)$"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=18, ge=1, le=50),
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[WatchlistItemOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    stmt = (
        select(WatchlistItem)
        .options(selectinload(WatchlistItem.movie), selectinload(WatchlistItem.show))
        .where(
            WatchlistItem.user_id == target.id,
            WatchlistItem.item_type.in_(["movie", "show"]),
        )
    )
    count_stmt = select(func.count(WatchlistItem.id)).where(
        WatchlistItem.user_id == target.id,
        WatchlistItem.item_type.in_(["movie", "show"]),
    )
    if item_type:
        stmt = stmt.where(WatchlistItem.item_type == item_type)
        count_stmt = count_stmt.where(WatchlistItem.item_type == item_type)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = list(
        (
            await db.execute(
                stmt.order_by(WatchlistItem.rank, WatchlistItem.listed_at.desc())
                .offset((page - 1) * limit)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    items = [
        WatchlistItemOut(
            id=item.id,
            item_type=item.item_type,
            rank=item.rank,
            listed_at=item.listed_at,
            notes=item.notes,
            movie=MovieOut.model_validate(item.movie) if item.movie else None,
            show=ShowOut.model_validate(item.show) if item.show else None,
        )
        for item in rows
    ]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.get("/feed", response_model=PaginatedOut[CommunityFeedItemOut])
async def get_following_feed(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[CommunityFeedItemOut]:
    following_ids = list(
        (
            await db.execute(
                select(UserFollow.following_id).where(
                    UserFollow.follower_id == user.id,
                    UserFollow.status == "accepted",
                )
            )
        )
        .scalars()
        .all()
    )
    if not following_ids:
        return build_paginated([], total=0, page=page, limit=limit)

    actors_by_id = {
        u.id: CommunityActorOut(id=u.id, username=u.username, display_name=u.display_name)
        for u in (
            await db.execute(
                select(User).where(User.id.in_(following_ids), User.is_active.is_(True))
            )
        )
        .scalars()
        .all()
    }
    if not actors_by_id:
        return build_paginated([], total=0, page=page, limit=limit)

    active_ids = list(actors_by_id.keys())
    window = page * limit

    hist_total = int(
        (
            await db.execute(
                select(func.count(WatchHistory.id)).where(
                    WatchHistory.user_id.in_(active_ids),
                    WatchHistory.item_type.in_(["movie", "episode"]),
                )
            )
        ).scalar_one()
        or 0
    )
    wl_total = int(
        (
            await db.execute(
                select(func.count(WatchlistItem.id)).where(
                    WatchlistItem.user_id.in_(active_ids),
                    WatchlistItem.item_type.in_(["movie", "show"]),
                )
            )
        ).scalar_one()
        or 0
    )
    total = hist_total + wl_total

    hist_rows = list(
        (
            await db.execute(
                select(WatchHistory)
                .options(
                    selectinload(WatchHistory.movie),
                    selectinload(WatchHistory.episode).selectinload(Episode.show),
                )
                .where(
                    WatchHistory.user_id.in_(active_ids),
                    WatchHistory.item_type.in_(["movie", "episode"]),
                )
                .order_by(WatchHistory.watched_at.desc(), WatchHistory.id.desc())
                .limit(window)
            )
        )
        .scalars()
        .all()
    )
    wl_rows = list(
        (
            await db.execute(
                select(WatchlistItem)
                .options(selectinload(WatchlistItem.movie), selectinload(WatchlistItem.show))
                .where(
                    WatchlistItem.user_id.in_(active_ids),
                    WatchlistItem.item_type.in_(["movie", "show"]),
                )
                .order_by(WatchlistItem.listed_at.desc(), WatchlistItem.id.desc())
                .limit(window)
            )
        )
        .scalars()
        .all()
    )

    events: list[CommunityFeedItemOut] = []
    for h in hist_rows:
        actor = actors_by_id.get(h.user_id)
        if actor is None:
            continue
        ts = ensure_utc(h.watched_at)
        if ts is None:
            continue
        if h.item_type == "movie" and h.movie is not None:
            events.append(
                CommunityFeedItemOut(
                    activity_type="watched_movie",
                    timestamp=ts,
                    user=actor,
                    movie=MovieOut.model_validate(h.movie),
                )
            )
        elif h.item_type == "episode" and h.episode is not None:
            events.append(
                CommunityFeedItemOut(
                    activity_type="watched_episode",
                    timestamp=ts,
                    user=actor,
                    show=(
                        ShowOut.model_validate(h.episode.show)
                        if h.episode.show is not None
                        else None
                    ),
                    episode=EpisodeOut.model_validate(h.episode),
                )
            )

    for w in wl_rows:
        actor = actors_by_id.get(w.user_id)
        if actor is None:
            continue
        ts = ensure_utc(w.listed_at)
        if ts is None:
            continue
        if w.item_type == "movie" and w.movie is not None:
            events.append(
                CommunityFeedItemOut(
                    activity_type="want_to_watch_movie",
                    timestamp=ts,
                    user=actor,
                    movie=MovieOut.model_validate(w.movie),
                )
            )
        elif w.item_type == "show" and w.show is not None:
            events.append(
                CommunityFeedItemOut(
                    activity_type="want_to_watch_show",
                    timestamp=ts,
                    user=actor,
                    show=ShowOut.model_validate(w.show),
                )
            )

    events.sort(key=lambda ev: ev.timestamp, reverse=True)
    offset = (page - 1) * limit
    return build_paginated(events[offset : offset + limit], total=total, page=page, limit=limit)
