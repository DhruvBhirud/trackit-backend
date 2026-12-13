import base64
import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from jose import JWTError, jwt
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthDeviceCode,
    OAuthToken,
    User,
    UserActivity,
    utcnow,
)

settings = get_settings()


def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _secret_fernet() -> Fernet:
    key = base64.urlsafe_b64encode(
        hashlib.sha256(get_settings().secret_key.encode("utf-8")).digest()
    )
    return Fernet(key)


def encrypt_user_secret(raw_value: str) -> str:
    return _secret_fernet().encrypt(raw_value.encode("utf-8")).decode("utf-8")


def decrypt_user_secret(encrypted: str | None) -> str | None:
    if not encrypted:
        return None
    try:
        return _secret_fernet().decrypt(encrypted.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return None


def mask_user_secret(raw_value: str | None) -> str | None:
    if not raw_value:
        return None
    if len(raw_value) <= 4:
        return "••••"
    return f"••••{raw_value[-4:]}"


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def create_access_token(user_id: int, expires_delta: timedelta | None = None) -> str:
    active_settings = get_settings()
    payload: dict[str, object] = {"sub": str(user_id), "type": "app_access"}
    if expires_delta is not None:
        payload["exp"] = utcnow() + expires_delta
    elif active_settings.access_token_expire_minutes > 0:
        payload["exp"] = utcnow() + timedelta(
            minutes=active_settings.access_token_expire_minutes
        )
    return jwt.encode(
        payload,
        active_settings.secret_key,
        algorithm=active_settings.algorithm,
    )


def decode_access_token(token: str) -> int | None:
    active_settings = get_settings()
    try:
        payload = jwt.decode(
            token, active_settings.secret_key, algorithms=[active_settings.algorithm]
        )
    except JWTError:
        return None
    if payload.get("type") != "app_access":
        return None
    sub = payload.get("sub")
    if sub is None:
        return None
    try:
        return int(sub)
    except (TypeError, ValueError):
        return None


def create_calendar_feed_token(user_id: int) -> str:
    """Create a long-lived token scoped strictly to reading a user's .ics feed."""
    active_settings = get_settings()
    return jwt.encode(
        {"sub": str(user_id), "type": "calendar_feed"},
        active_settings.secret_key,
        algorithm=active_settings.algorithm,
    )


def decode_calendar_feed_token(token: str) -> int | None:
    active_settings = get_settings()
    try:
        payload = jwt.decode(
            token, active_settings.secret_key, algorithms=[active_settings.algorithm]
        )
    except JWTError:
        return None
    if payload.get("type") != "calendar_feed":
        return None
    sub = payload.get("sub")
    if sub is None:
        return None
    try:
        return int(sub)
    except (TypeError, ValueError):
        return None


async def register_user(
    db: AsyncSession,
    *,
    username: str,
    email: str,
    password: str,
    display_name: str = "",
    timezone: str = "UTC",
) -> User:
    user = User(
        username=username.strip(),
        email=email.strip().lower(),
        hashed_password=hash_password(password),
        display_name=display_name.strip() or username.strip(),
        timezone=timezone,
    )
    db.add(user)
    await db.flush()
    db.add(UserActivity(user_id=user.id, all_updated_at=utcnow()))
    await db.commit()
    await db.refresh(user)
    return user


async def authenticate_user(db: AsyncSession, identifier: str, password: str) -> User | None:
    ident = identifier.strip()
    stmt = select(User).where(
        or_(User.username == ident, User.email == ident.lower())
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user


async def create_oauth_client(
    db: AsyncSession,
    *,
    owner: User,
    name: str,
    description: str,
    redirect_uris: list[str],
) -> tuple[OAuthClient, str]:
    client_id = secrets.token_hex(24)
    raw_secret = secrets.token_urlsafe(36)
    client = OAuthClient(
        user_id=owner.id,
        client_id=client_id,
        client_secret_hash=hash_token(raw_secret),
        name=name.strip(),
        description=description.strip(),
        redirect_uris=redirect_uris,
    )
    db.add(client)
    await db.commit()
    await db.refresh(client)
    return client, raw_secret


async def get_oauth_client(db: AsyncSession, client_id: str) -> OAuthClient | None:
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    return result.scalar_one_or_none()


def verify_oauth_client_secret(client: OAuthClient, client_secret: str) -> bool:
    return secrets.compare_digest(client.client_secret_hash, hash_token(client_secret))


async def issue_authorization_code(
    db: AsyncSession,
    *,
    client_id: str,
    user_id: int,
    redirect_uri: str,
    scope: str = "public",
    state: str | None = None,
) -> str:
    raw_code = secrets.token_urlsafe(32)
    record = OAuthAuthorizationCode(
        code_hash=hash_token(raw_code),
        client_id=client_id,
        user_id=user_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state,
        expires_at=utcnow() + timedelta(minutes=10),
        used=False,
    )
    db.add(record)
    await db.commit()
    return raw_code


async def issue_oauth_token_pair(
    db: AsyncSession,
    *,
    user_id: int,
    client_id: str,
    scope: str = "public",
) -> tuple[OAuthToken, str, str]:
    raw_access = secrets.token_urlsafe(40)
    raw_refresh = secrets.token_urlsafe(40)
    now = utcnow()
    expires_in = settings.oauth_token_expire_seconds
    token = OAuthToken(
        access_token_hash=hash_token(raw_access),
        refresh_token_hash=hash_token(raw_refresh),
        user_id=user_id,
        client_id=client_id,
        scope=scope,
        expires_at=now + timedelta(seconds=expires_in),
        refresh_expires_at=now + timedelta(days=180),
        created_at=now,
    )
    db.add(token)
    await db.commit()
    await db.refresh(token)
    return token, raw_access, raw_refresh


async def create_device_code(db: AsyncSession, *, client_id: str) -> tuple[OAuthDeviceCode, str]:
    raw_device = secrets.token_hex(32)
    # 8-char uppercase unambiguous user code (e.g. ABCD1234)
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    user_code = "".join(secrets.choice(alphabet) for _ in range(8))
    now = utcnow()
    rec = OAuthDeviceCode(
        device_code_hash=hash_token(raw_device),
        user_code=user_code,
        client_id=client_id,
        status="pending",
        interval=5,
        expires_at=now + timedelta(seconds=600),
        created_at=now,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    return rec, raw_device
