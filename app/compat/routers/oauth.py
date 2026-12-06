from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.schemas import (
    OAuthDeviceCodeIn,
    OAuthDeviceCodeOut,
    OAuthDeviceTokenIn,
    OAuthRevokeIn,
    OAuthTokenIn,
    OAuthTokenOut,
)
from app.config import get_settings
from app.database import get_db
from app.models import OAuthAuthorizationCode, OAuthDeviceCode, OAuthToken, utcnow
from app.services.auth_service import (
    create_device_code,
    ensure_utc,
    get_oauth_client,
    hash_token,
    issue_oauth_token_pair,
    verify_oauth_client_secret,
)

router = APIRouter(prefix="/oauth", tags=["compat-oauth"])
settings = get_settings()


@router.get("/authorize")
async def oauth_authorize(
    response_type: str = Query(...),
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    state: str | None = Query(default=None),
    scope: str = Query(default="public"),
    db: AsyncSession = Depends(get_db),
):
    if response_type != "code":
        raise HTTPException(status_code=400, detail="Unsupported response_type")
    client = await get_oauth_client(db, client_id)
    if client is None:
        raise HTTPException(status_code=400, detail="Invalid client_id")
    if redirect_uri not in (client.redirect_uris or []):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "app_name": client.name,
    }
    if state is not None:
        params["state"] = state
    target = f"{settings.frontend_base_url.rstrip('/')}/oauth/authorize?{urlencode(params)}"
    return RedirectResponse(url=target, status_code=302)


@router.post("/token", response_model=OAuthTokenOut)
async def oauth_token(
    body: OAuthTokenIn, db: AsyncSession = Depends(get_db)
) -> OAuthTokenOut:
    client = await get_oauth_client(db, body.client_id)
    if client is None or not verify_oauth_client_secret(client, body.client_secret):
        raise HTTPException(status_code=401, detail="Invalid client credentials")

    if body.grant_type == "authorization_code":
        if not body.code or not body.redirect_uri:
            raise HTTPException(status_code=400, detail="code and redirect_uri are required")
        res = await db.execute(
            select(OAuthAuthorizationCode).where(
                OAuthAuthorizationCode.code_hash == hash_token(body.code),
                OAuthAuthorizationCode.client_id == body.client_id,
            )
        )
        auth_code = res.scalar_one_or_none()
        if auth_code is None or auth_code.used:
            raise HTTPException(status_code=400, detail="Invalid authorization code")
        exp = ensure_utc(auth_code.expires_at)
        if exp is not None and exp < utcnow():
            raise HTTPException(status_code=400, detail="Authorization code expired")
        if auth_code.redirect_uri != body.redirect_uri:
            raise HTTPException(status_code=400, detail="redirect_uri mismatch")

        auth_code.used = True
        token, raw_access, raw_refresh = await issue_oauth_token_pair(
            db,
            user_id=auth_code.user_id,
            client_id=client.client_id,
            scope=auth_code.scope,
        )
        return OAuthTokenOut(
            access_token=raw_access,
            expires_in=settings.oauth_token_expire_seconds,
            refresh_token=raw_refresh,
            scope=token.scope,
            created_at=int(ensure_utc(token.created_at).timestamp()),
        )

    if body.grant_type == "refresh_token":
        if not body.refresh_token:
            raise HTTPException(status_code=400, detail="refresh_token is required")
        res = await db.execute(
            select(OAuthToken).where(
                OAuthToken.refresh_token_hash == hash_token(body.refresh_token),
                OAuthToken.client_id == body.client_id,
            )
        )
        existing = res.scalar_one_or_none()
        if existing is None or existing.revoked_at is not None:
            raise HTTPException(status_code=401, detail="Invalid refresh token")
        refresh_exp = ensure_utc(existing.refresh_expires_at)
        if refresh_exp is not None and refresh_exp < utcnow():
            raise HTTPException(status_code=401, detail="Refresh token expired")

        existing.revoked_at = utcnow()
        token, raw_access, raw_refresh = await issue_oauth_token_pair(
            db,
            user_id=existing.user_id,
            client_id=client.client_id,
            scope=existing.scope,
        )
        return OAuthTokenOut(
            access_token=raw_access,
            expires_in=settings.oauth_token_expire_seconds,
            refresh_token=raw_refresh,
            scope=token.scope,
            created_at=int(ensure_utc(token.created_at).timestamp()),
        )

    raise HTTPException(status_code=400, detail="Unsupported grant_type")


@router.post("/device/code", response_model=OAuthDeviceCodeOut)
async def oauth_device_code(
    body: OAuthDeviceCodeIn, db: AsyncSession = Depends(get_db)
) -> OAuthDeviceCodeOut:
    client = await get_oauth_client(db, body.client_id)
    if client is None:
        raise HTTPException(status_code=401, detail="Invalid client_id")
    rec, raw_device = await create_device_code(db, client_id=client.client_id)
    return OAuthDeviceCodeOut(
        device_code=raw_device,
        user_code=rec.user_code,
        verification_url=f"{settings.frontend_base_url.rstrip('/')}/activate",
        expires_in=600,
        interval=rec.interval,
    )


@router.post("/device/token")
async def oauth_device_token(body: OAuthDeviceTokenIn, db: AsyncSession = Depends(get_db)):
    client = await get_oauth_client(db, body.client_id)
    if client is None or not verify_oauth_client_secret(client, body.client_secret):
        raise HTTPException(status_code=401, detail="Invalid client credentials")

    res = await db.execute(
        select(OAuthDeviceCode).where(
            OAuthDeviceCode.device_code_hash == hash_token(body.code),
            OAuthDeviceCode.client_id == body.client_id,
        )
    )
    device = res.scalar_one_or_none()
    if device is None:
        return JSONResponse(status_code=404, content={"error": "invalid_code"})

    now = utcnow()
    exp = ensure_utc(device.expires_at)
    if exp is not None and exp < now:
        return JSONResponse(status_code=410, content={"error": "expired_token"})

    if device.status == "used":
        return JSONResponse(status_code=409, content={"error": "already_used"})
    if device.status == "denied":
        return JSONResponse(status_code=418, content={"error": "access_denied"})

    if device.last_polled_at is not None:
        last_poll = ensure_utc(device.last_polled_at)
        if last_poll is not None and (now - last_poll) < timedelta(seconds=device.interval):
            device.last_polled_at = now
            await db.commit()
            return JSONResponse(status_code=429, content={"error": "slow_down"})

    device.last_polled_at = now
    if device.status == "pending":
        await db.commit()
        return JSONResponse(status_code=400, content={"error": "authorization_pending"})

    if device.status == "authorized" and device.user_id is not None:
        device.status = "used"
        token, raw_access, raw_refresh = await issue_oauth_token_pair(
            db, user_id=device.user_id, client_id=client.client_id
        )
        return OAuthTokenOut(
            access_token=raw_access,
            expires_in=settings.oauth_token_expire_seconds,
            refresh_token=raw_refresh,
            scope=token.scope,
            created_at=int(ensure_utc(token.created_at).timestamp()),
        )

    return JSONResponse(status_code=400, content={"error": "authorization_pending"})


@router.post("/revoke")
async def oauth_revoke(body: OAuthRevokeIn, db: AsyncSession = Depends(get_db)):
    client = await get_oauth_client(db, body.client_id)
    if client is None or not verify_oauth_client_secret(client, body.client_secret):
        raise HTTPException(status_code=401, detail="Invalid client credentials")

    token_hash = hash_token(body.token)
    res = await db.execute(
        select(OAuthToken).where(
            OAuthToken.client_id == body.client_id,
            or_(
                OAuthToken.access_token_hash == token_hash,
                OAuthToken.refresh_token_hash == token_hash,
            ),
        )
    )
    tok = res.scalar_one_or_none()
    if tok is not None and tok.revoked_at is None:
        tok.revoked_at = utcnow()
        await db.commit()
    return {}
