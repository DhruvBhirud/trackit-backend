from fastapi import Depends, Header, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compat.rate_limit import build_ratelimit_header
from app.database import get_db
from app.models import OAuthClient, OAuthToken, User, utcnow
from app.services.auth_service import ensure_utc, get_oauth_client, hash_token

trakt_bearer = HTTPBearer(auto_error=False)


async def trakt_headers(
    response: Response,
    trakt_api_version: str | None = Header(default=None, alias="trakt-api-version"),
    trakt_api_key: str | None = Header(default=None, alias="trakt-api-key"),
    db: AsyncSession = Depends(get_db),
) -> OAuthClient:
    if trakt_api_version != "2":
        raise HTTPException(status_code=400, detail="Invalid or missing trakt-api-version")
    if not trakt_api_key:
        raise HTTPException(status_code=403, detail="Missing trakt-api-key")
    client = await get_oauth_client(db, trakt_api_key)
    if client is None:
        raise HTTPException(status_code=403, detail="Invalid API key")
    response.headers["X-Ratelimit"] = build_ratelimit_header()
    return client


async def _resolve_user_from_token(
    db: AsyncSession, raw_token: str | None
) -> User | None:
    if not raw_token:
        return None
    token_hash = hash_token(raw_token)
    res = await db.execute(select(OAuthToken).where(OAuthToken.access_token_hash == token_hash))
    token = res.scalar_one_or_none()
    if token is None or token.revoked_at is not None:
        return None
    exp = ensure_utc(token.expires_at)
    if exp is not None and exp < utcnow():
        return None
    user_res = await db.execute(select(User).where(User.id == token.user_id))
    user = user_res.scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    return user


async def trakt_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(trakt_bearer),
    db: AsyncSession = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    user = await _resolve_user_from_token(db, credentials.credentials)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired Bearer token")
    return user


async def trakt_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(trakt_bearer),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    if credentials is None or not credentials.credentials:
        return None
    return await _resolve_user_from_token(db, credentials.credentials)
