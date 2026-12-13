from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.deps import get_current_user, get_optional_user
from app.models import CustomList, CustomListItem, Movie, Show, User, utcnow
from app.routers.community import _ensure_can_view_user, _get_active_user_by_username
from app.schemas import (
    CustomListCreateIn,
    CustomListDetailOut,
    CustomListItemAddIn,
    CustomListItemOut,
    CustomListReorderIn,
    CustomListSummaryOut,
    CustomListUpdateIn,
    MovieOut,
    ShowOut,
)

router = APIRouter(prefix="/api/v1/lists", tags=["lists"])


def _to_list_item_out(item: CustomListItem) -> CustomListItemOut:
    return CustomListItemOut(
        id=item.id,
        list_id=item.list_id,
        item_type=item.item_type,
        position=item.position,
        notes=item.notes,
        added_at=item.added_at,
        movie=MovieOut.model_validate(item.movie) if item.movie is not None else None,
        show=ShowOut.model_validate(item.show) if item.show is not None else None,
    )


async def _build_list_summaries(
    db: AsyncSession,
    lists: list[CustomList],
    *,
    owner_usernames: dict[int, str],
    check_item_type: str | None = None,
    check_item_id: int | None = None,
) -> list[CustomListSummaryOut]:
    if not lists:
        return []
    list_ids = [lst.id for lst in lists]

    item_rows = list(
        (
            await db.execute(
                select(CustomListItem)
                .options(selectinload(CustomListItem.movie), selectinload(CustomListItem.show))
                .where(CustomListItem.list_id.in_(list_ids))
                .order_by(CustomListItem.list_id.asc(), CustomListItem.position.asc())
            )
        )
        .scalars()
        .all()
    )
    items_by_list: dict[int, list[CustomListItem]] = {lid: [] for lid in list_ids}
    for row in item_rows:
        items_by_list.setdefault(row.list_id, []).append(row)

    out: list[CustomListSummaryOut] = []
    for lst in lists:
        members = items_by_list.get(lst.id, [])
        posters: list[str] = []
        contains = False
        for m in members:
            poster = (
                m.movie.poster_path
                if m.item_type == "movie" and m.movie is not None
                else (m.show.poster_path if m.show is not None else "")
            )
            if poster and len(posters) < 4:
                posters.append(poster)
            if check_item_type and check_item_id is not None and m.item_type == check_item_type:
                target_id = m.movie_id if check_item_type == "movie" else m.show_id
                if target_id == check_item_id:
                    contains = True

        out.append(
            CustomListSummaryOut(
                id=lst.id,
                user_id=lst.user_id,
                owner_username=owner_usernames.get(lst.user_id, ""),
                name=lst.name,
                description=lst.description,
                is_public=lst.is_public,
                items_count=len(members),
                created_at=lst.created_at,
                updated_at=lst.updated_at,
                contains_item=contains,
                preview_posters=posters,
            )
        )
    return out


async def _load_owned_list(db: AsyncSession, list_id: int, user_id: int) -> CustomList:
    lst = (
        await db.execute(select(CustomList).where(CustomList.id == list_id))
    ).scalar_one_or_none()
    if lst is None:
        raise HTTPException(status_code=404, detail="List not found")
    if lst.user_id != user_id:
        raise HTTPException(status_code=403, detail="Not authorized to modify this list")
    return lst


async def _load_list_detail_out(
    db: AsyncSession, lst: CustomList, owner_username: str
) -> CustomListDetailOut:
    items = list(
        (
            await db.execute(
                select(CustomListItem)
                .options(selectinload(CustomListItem.movie), selectinload(CustomListItem.show))
                .where(CustomListItem.list_id == lst.id)
                .order_by(CustomListItem.position.asc(), CustomListItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    posters: list[str] = []
    for item in items:
        poster = (
            item.movie.poster_path
            if item.item_type == "movie" and item.movie is not None
            else (item.show.poster_path if item.show is not None else "")
        )
        if poster and len(posters) < 4:
            posters.append(poster)

    return CustomListDetailOut(
        id=lst.id,
        user_id=lst.user_id,
        owner_username=owner_username,
        name=lst.name,
        description=lst.description,
        is_public=lst.is_public,
        items_count=len(items),
        created_at=lst.created_at,
        updated_at=lst.updated_at,
        contains_item=False,
        preview_posters=posters,
        items=[_to_list_item_out(i) for i in items],
    )


@router.get("", response_model=list[CustomListSummaryOut])
async def list_my_lists(
    item_type: str | None = Query(default=None, pattern=r"^(movie|show)$"),
    item_id: int | None = Query(default=None, ge=1),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[CustomListSummaryOut]:
    lists = list(
        (
            await db.execute(
                select(CustomList)
                .where(CustomList.user_id == user.id)
                .order_by(CustomList.updated_at.desc(), CustomList.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return await _build_list_summaries(
        db,
        lists,
        owner_usernames={user.id: user.username},
        check_item_type=item_type,
        check_item_id=item_id,
    )


@router.post("", response_model=CustomListSummaryOut, status_code=status.HTTP_201_CREATED)
async def create_list(
    body: CustomListCreateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CustomListSummaryOut:
    now = utcnow()
    lst = CustomList(
        user_id=user.id,
        name=body.name,
        description=body.description.strip(),
        is_public=body.is_public,
        created_at=now,
        updated_at=now,
    )
    db.add(lst)
    await db.commit()
    await db.refresh(lst)
    return CustomListSummaryOut(
        id=lst.id,
        user_id=lst.user_id,
        owner_username=user.username,
        name=lst.name,
        description=lst.description,
        is_public=lst.is_public,
        items_count=0,
        created_at=lst.created_at,
        updated_at=lst.updated_at,
        contains_item=False,
        preview_posters=[],
    )


@router.get("/users/{username}", response_model=list[CustomListSummaryOut])
async def list_user_public_lists(
    username: str,
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> list[CustomListSummaryOut]:
    target = await _get_active_user_by_username(db, username)
    await _ensure_can_view_user(db, target, viewer)

    is_owner = viewer is not None and viewer.id == target.id
    stmt = select(CustomList).where(CustomList.user_id == target.id)
    if not is_owner:
        stmt = stmt.where(CustomList.is_public.is_(True))
    lists = list(
        (await db.execute(stmt.order_by(CustomList.updated_at.desc(), CustomList.id.desc())))
        .scalars()
        .all()
    )
    return await _build_list_summaries(
        db, lists, owner_usernames={target.id: target.username}
    )


@router.get("/{list_id}", response_model=CustomListDetailOut)
async def get_list_detail(
    list_id: int,
    viewer: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> CustomListDetailOut:
    lst = (
        await db.execute(
            select(CustomList)
            .options(selectinload(CustomList.owner))
            .where(CustomList.id == list_id)
        )
    ).scalar_one_or_none()
    if lst is None:
        raise HTTPException(status_code=404, detail="List not found")

    is_owner = viewer is not None and viewer.id == lst.user_id
    if not is_owner:
        if not lst.is_public:
            raise HTTPException(status_code=403, detail="This list is private")
        await _ensure_can_view_user(db, lst.owner, viewer)

    return await _load_list_detail_out(db, lst, lst.owner.username)


@router.patch("/{list_id}", response_model=CustomListSummaryOut)
async def update_list(
    list_id: int,
    body: CustomListUpdateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CustomListSummaryOut:
    lst = await _load_owned_list(db, list_id, user.id)
    if body.name is not None:
        lst.name = body.name
    if body.description is not None:
        lst.description = body.description.strip()
    if body.is_public is not None:
        lst.is_public = body.is_public
    lst.updated_at = utcnow()
    await db.commit()
    summaries = await _build_list_summaries(
        db, [lst], owner_usernames={user.id: user.username}
    )
    return summaries[0]


@router.delete("/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_list(
    list_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    lst = await _load_owned_list(db, list_id, user.id)
    await db.delete(lst)
    await db.commit()


@router.post(
    "/{list_id}/items",
    response_model=CustomListItemOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_item_to_list(
    list_id: int,
    body: CustomListItemAddIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CustomListItemOut:
    lst = await _load_owned_list(db, list_id, user.id)

    if body.item_type == "movie":
        exists_row = (
            await db.execute(select(Movie.id).where(Movie.id == body.item_id))
        ).scalar_one_or_none()
        if exists_row is None:
            raise HTTPException(status_code=404, detail="Movie not found")
        fk_col = CustomListItem.movie_id
    else:
        exists_row = (
            await db.execute(select(Show.id).where(Show.id == body.item_id))
        ).scalar_one_or_none()
        if exists_row is None:
            raise HTTPException(status_code=404, detail="Show not found")
        fk_col = CustomListItem.show_id

    existing = (
        await db.execute(
            select(CustomListItem).where(
                CustomListItem.list_id == lst.id,
                CustomListItem.item_type == body.item_type,
                fk_col == body.item_id,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        max_pos = int(
            (
                await db.execute(
                    select(func.coalesce(func.max(CustomListItem.position), 0)).where(
                        CustomListItem.list_id == lst.id
                    )
                )
            ).scalar_one()
            or 0
        )
        kwargs = {f"{body.item_type}_id": body.item_id}
        item = CustomListItem(
            list_id=lst.id,
            item_type=body.item_type,
            position=max_pos + 1,
            notes=body.notes.strip() if body.notes else None,
            **kwargs,
        )
        db.add(item)
        lst.updated_at = utcnow()
        await db.commit()
        target_id = item.id
    else:
        if body.notes is not None:
            existing.notes = body.notes.strip() or None
            lst.updated_at = utcnow()
            await db.commit()
        target_id = existing.id

    loaded = (
        await db.execute(
            select(CustomListItem)
            .options(selectinload(CustomListItem.movie), selectinload(CustomListItem.show))
            .where(CustomListItem.id == target_id)
        )
    ).scalar_one()
    return _to_list_item_out(loaded)


@router.delete("/{list_id}/items/by-media", status_code=status.HTTP_204_NO_CONTENT)
async def remove_item_from_list_by_media(
    list_id: int,
    item_type: str = Query(pattern=r"^(movie|show)$"),
    item_id: int = Query(ge=1),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    lst = await _load_owned_list(db, list_id, user.id)
    fk_col = CustomListItem.movie_id if item_type == "movie" else CustomListItem.show_id
    res = await db.execute(
        delete(CustomListItem).where(
            CustomListItem.list_id == lst.id,
            CustomListItem.item_type == item_type,
            fk_col == item_id,
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Item not found in list")
    await _renumber_positions(db, lst.id)
    lst.updated_at = utcnow()
    await db.commit()


@router.delete("/{list_id}/items/{list_item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_item_from_list(
    list_id: int,
    list_item_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    lst = await _load_owned_list(db, list_id, user.id)
    res = await db.execute(
        delete(CustomListItem).where(
            CustomListItem.id == list_item_id,
            CustomListItem.list_id == lst.id,
        )
    )
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="List item not found")
    await _renumber_positions(db, lst.id)
    lst.updated_at = utcnow()
    await db.commit()


async def _renumber_positions(db: AsyncSession, list_id: int) -> None:
    remaining = list(
        (
            await db.execute(
                select(CustomListItem)
                .where(CustomListItem.list_id == list_id)
                .order_by(CustomListItem.position.asc(), CustomListItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    for idx, row in enumerate(remaining, start=1):
        row.position = idx


@router.put("/{list_id}/reorder", response_model=CustomListDetailOut)
async def reorder_list_items(
    list_id: int,
    body: CustomListReorderIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CustomListDetailOut:
    lst = await _load_owned_list(db, list_id, user.id)
    items = list(
        (
            await db.execute(
                select(CustomListItem)
                .where(CustomListItem.list_id == lst.id)
                .order_by(CustomListItem.position.asc(), CustomListItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    by_id = {item.id: item for item in items}
    ordered_ids: list[int] = []
    seen: set[int] = set()
    for iid in body.item_ids:
        if iid in by_id and iid not in seen:
            ordered_ids.append(iid)
            seen.add(iid)
    for item in items:
        if item.id not in seen:
            ordered_ids.append(item.id)

    for pos, iid in enumerate(ordered_ids, start=1):
        by_id[iid].position = pos
    lst.updated_at = utcnow()
    await db.commit()
    return await _load_list_detail_out(db, lst, user.username)
