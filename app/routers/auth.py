from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.deps import get_current_user
from app.models import Notification, OAuthClient, OAuthDeviceCode, User, UserFollow, utcnow
from app.schemas import (
    AuthTokenOut,
    OAuthClientCreatedOut,
    OAuthClientCreateIn,
    OAuthClientOut,
    PaginatedOut,
    TMDBKeyTestIn,
    TMDBKeyTestOut,
    UserLoginIn,
    UserOut,
    UserProfileUpdateIn,
    UserRegisterIn,
    build_paginated,
)
from app.services.auth_service import (
    authenticate_user,
    create_access_token,
    create_oauth_client,
    decrypt_user_secret,
    encrypt_user_secret,
    ensure_utc,
    get_oauth_client,
    issue_authorization_code,
    mask_user_secret,
    register_user,
)
from app.services.tmdb_client import TMDBClient

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _to_user_out(user: User) -> UserOut:
    raw_key = decrypt_user_secret(user.tmdb_api_key)
    out = UserOut.model_validate(user)
    out.has_custom_tmdb_api_key = bool(raw_key)
    out.tmdb_api_key_masked = mask_user_secret(raw_key)
    return out


class OAuthConsentApproveIn(BaseModel):
    client_id: str
    redirect_uri: str
    state: str | None = None
    scope: str = "public"
    approved: bool = True


class DeviceActivateIn(BaseModel):
    user_code: str
    approved: bool = True


@router.post("/register", response_model=AuthTokenOut, status_code=status.HTTP_201_CREATED)
async def register(body: UserRegisterIn, db: AsyncSession = Depends(get_db)) -> AuthTokenOut:
    existing = await db.execute(
        select(User).where(
            or_(User.username == body.username.strip(), User.email == body.email.strip().lower())
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username or email already registered",
        )
    user = await register_user(
        db,
        username=body.username,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        timezone=body.timezone,
    )
    token = create_access_token(user.id)
    return AuthTokenOut(access_token=token, user=_to_user_out(user))


@router.post("/login", response_model=AuthTokenOut)
async def login(body: UserLoginIn, db: AsyncSession = Depends(get_db)) -> AuthTokenOut:
    user = await authenticate_user(db, body.identifier, body.password)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )
    token = create_access_token(user.id)
    return AuthTokenOut(access_token=token, user=_to_user_out(user))


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)) -> UserOut:
    return _to_user_out(user)


@router.patch("/me", response_model=UserOut)
async def update_me(
    body: UserProfileUpdateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    if body.display_name is not None:
        user.display_name = body.display_name.strip()

    if body.notify_new_episodes is not None:
        user.notify_new_episodes = body.notify_new_episodes

    if body.notify_movie_releases is not None:
        user.notify_movie_releases = body.notify_movie_releases

    if body.watch_region is not None:
        user.watch_region = body.watch_region.strip().upper()

    if body.streaming_subscriptions is not None:
        deduped: list[dict[str, object]] = []
        seen_ids: set[int] = set()
        for sub in body.streaming_subscriptions:
            if sub.provider_id in seen_ids:
                continue
            seen_ids.add(sub.provider_id)
            deduped.append(
                {
                    "provider_id": sub.provider_id,
                    "provider_name": sub.provider_name.strip(),
                    "logo_path": sub.logo_path.strip(),
                }
            )
        user.streaming_subscriptions = deduped

    if "tmdb_api_key" in body.model_fields_set:
        if body.tmdb_api_key:
            user.tmdb_api_key = encrypt_user_secret(body.tmdb_api_key)
        else:
            user.tmdb_api_key = None

    became_public = False
    if body.is_private is not None and body.is_private != user.is_private:
        became_public = user.is_private and not body.is_private
        user.is_private = body.is_private

    if became_public:
        pending_followers = list(
            (
                await db.execute(
                    select(UserFollow.follower_id).where(
                        UserFollow.following_id == user.id,
                        UserFollow.status == "pending",
                    )
                )
            )
            .scalars()
            .all()
        )
        if pending_followers:
            await db.execute(
                update(UserFollow)
                .where(
                    UserFollow.following_id == user.id,
                    UserFollow.status == "pending",
                )
                .values(status="accepted")
            )
            await db.execute(
                update(Notification)
                .where(
                    Notification.user_id == user.id,
                    Notification.type == "follow_request",
                    Notification.actor_id.in_(pending_followers),
                )
                .values(type="new_follower")
            )

    await db.commit()
    await db.refresh(user)
    return _to_user_out(user)


@router.post("/me/tmdb-test", response_model=TMDBKeyTestOut)
async def test_tmdb_api_key(
    body: TMDBKeyTestIn | None = None,
    user: User = Depends(get_current_user),
) -> TMDBKeyTestOut:
    candidate = (
        body.api_key.strip()
        if body and body.api_key and body.api_key.strip()
        else decrypt_user_secret(user.tmdb_api_key)
    )
    if not candidate:
        return TMDBKeyTestOut(
            valid=False,
            detail="No custom TMDB API key entered or saved.",
        )
    client = TMDBClient(
        api_key=candidate,
        base_url=get_settings().tmdb_base_url,
        fallback_api_key="",
    )
    valid, detail = await client.test_credentials()
    return TMDBKeyTestOut(valid=valid, detail=detail)


@router.get("/oauth-apps", response_model=PaginatedOut[OAuthClientOut])
async def list_oauth_apps(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaginatedOut[OAuthClientOut]:
    total = int(
        (
            await db.execute(
                select(func.count(OAuthClient.id)).where(OAuthClient.user_id == user.id)
            )
        ).scalar_one()
        or 0
    )
    res = await db.execute(
        select(OAuthClient)
        .where(OAuthClient.user_id == user.id)
        .order_by(OAuthClient.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    items = [OAuthClientOut.model_validate(c) for c in res.scalars().all()]
    return build_paginated(items, total=total, page=page, limit=limit)


@router.post(
    "/oauth-apps", response_model=OAuthClientCreatedOut, status_code=status.HTTP_201_CREATED
)
async def create_oauth_app(
    body: OAuthClientCreateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OAuthClientCreatedOut:
    client, raw_secret = await create_oauth_client(
        db,
        owner=user,
        name=body.name,
        description=body.description,
        redirect_uris=body.redirect_uris,
    )
    return OAuthClientCreatedOut(
        id=client.id,
        client_id=client.client_id,
        name=client.name,
        description=client.description,
        redirect_uris=client.redirect_uris,
        created_at=client.created_at,
        client_secret=raw_secret,
    )


@router.delete("/oauth-apps/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_oauth_app(
    client_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    res = await db.execute(
        select(OAuthClient).where(
            OAuthClient.client_id == client_id, OAuthClient.user_id == user.id
        )
    )
    client = res.scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="App not found")
    await db.delete(client)
    await db.commit()


@router.post("/oauth-consent")
async def oauth_consent(
    body: OAuthConsentApproveIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str | None]:
    client = await get_oauth_client(db, body.client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Unknown OAuth client")
    if body.redirect_uri not in (client.redirect_uris or []):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")
    if not body.approved:
        return {"status": "denied", "code": None, "state": body.state}
    code = await issue_authorization_code(
        db,
        client_id=client.client_id,
        user_id=user.id,
        redirect_uri=body.redirect_uri,
        scope=body.scope,
        state=body.state,
    )
    return {"status": "approved", "code": code, "state": body.state}


@router.post("/device-activate")
async def device_activate(
    body: DeviceActivateIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    normalized = body.user_code.strip().upper().replace("-", "")
    res = await db.execute(
        select(OAuthDeviceCode).where(OAuthDeviceCode.user_code == normalized)
    )
    device = res.scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail="Invalid activation code")
    exp = ensure_utc(device.expires_at)
    if exp is not None and exp < utcnow():
        raise HTTPException(status_code=410, detail="Activation code expired")
    if device.status != "pending":
        raise HTTPException(status_code=409, detail="Activation code already processed")

    device.user_id = user.id
    device.status = "authorized" if body.approved else "denied"
    await db.commit()
    return {"status": device.status}
