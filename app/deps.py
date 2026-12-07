from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.database import async_session_factory, get_db
from app.models import OAuthToken, User, utcnow
from app.services.auth_service import (
    decode_access_token,
    decrypt_user_secret,
    ensure_utc,
    hash_token,
)
from app.services.tmdb_client import TMDBClient

bearer_scheme = HTTPBearer(auto_error=False)


async def _resolve_request_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    db: AsyncSession,
    *,
    allow_oauth_token: bool = False,
) -> User | None:
    if hasattr(request.state, "_resolved_user"):
        cached = request.state._resolved_user
        if cached is not None or not allow_oauth_token:
            return cached

    if credentials is None or not credentials.credentials:
        request.state._resolved_user = None
        return None

    user: User | None = None
    user_id = decode_access_token(credentials.credentials)
    if user_id is not None:
        res = await db.execute(select(User).where(User.id == user_id))
        cand = res.scalar_one_or_none()
        if cand is not None and cand.is_active:
            user = cand
    elif allow_oauth_token:
        token_hash = hash_token(credentials.credentials)
        res = await db.execute(
            select(OAuthToken, User)
            .join(User, OAuthToken.user_id == User.id)
            .where(OAuthToken.access_token_hash == token_hash)
        )
        row = res.one_or_none()
        if row is not None:
            token, cand = row
            exp = ensure_utc(token.expires_at)
            if (
                token.revoked_at is None
                and cand.is_active
                and (exp is None or exp >= utcnow())
            ):
                user = cand

    request.state._resolved_user = user
    return user


async def get_tmdb_client(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> TMDBClient:
    settings = get_settings()
    user = await _resolve_request_user(
        request, credentials, db, allow_oauth_token=True
    )
    custom_key = decrypt_user_secret(user.tmdb_api_key) if user is not None else None
    if custom_key:
        return TMDBClient(api_key=custom_key, fallback_api_key=settings.tmdb_api_key)
    return TMDBClient()


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return async_session_factory


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    if decode_access_token(credentials.credentials) is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    user = await _resolve_request_user(request, credentials, db)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )
    return user


async def get_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    return await _resolve_request_user(request, credentials, db)
