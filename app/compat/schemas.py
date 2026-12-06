from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import BaseModel, Field, PlainSerializer


def format_trakt_datetime(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    ms = dt.microsecond // 1000
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms:03d}Z"


TraktDatetime = Annotated[
    datetime,
    PlainSerializer(lambda v: format_trakt_datetime(v), return_type=str, when_used="json"),
]


class TraktIds(BaseModel):
    trakt: int | None = None
    slug: str | None = None
    imdb: str | None = None
    tmdb: int | None = None
    tvdb: int | None = None


class SyncEpisodeItem(BaseModel):
    number: int | None = None
    ids: TraktIds | None = None
    watched_at: datetime | str | None = None
    listed_at: datetime | None = None
    rated_at: datetime | None = None
    rating: int | None = Field(default=None, ge=1, le=10)
    notes: str | None = None


class SyncSeasonItem(BaseModel):
    number: int | None = None
    ids: TraktIds | None = None
    watched_at: datetime | str | None = None
    listed_at: datetime | None = None
    rated_at: datetime | None = None
    rating: int | None = Field(default=None, ge=1, le=10)
    episodes: list[SyncEpisodeItem] | None = None


class SyncMovieItem(BaseModel):
    title: str | None = None
    year: int | None = None
    ids: TraktIds
    watched_at: datetime | str | None = None
    listed_at: datetime | None = None
    rated_at: datetime | None = None
    rating: int | None = Field(default=None, ge=1, le=10)
    notes: str | None = None


class SyncShowItem(BaseModel):
    title: str | None = None
    year: int | None = None
    ids: TraktIds
    watched_at: datetime | str | None = None
    listed_at: datetime | None = None
    rated_at: datetime | None = None
    rating: int | None = Field(default=None, ge=1, le=10)
    notes: str | None = None
    seasons: list[SyncSeasonItem] | None = None


class SyncItemsIn(BaseModel):
    movies: list[SyncMovieItem] = []
    shows: list[SyncShowItem] = []
    seasons: list[SyncSeasonItem] = []
    episodes: list[SyncEpisodeItem] = []
    ids: list[int] = []


class ScrobbleMovieIn(BaseModel):
    title: str | None = None
    year: int | None = None
    ids: TraktIds


class ScrobbleShowIn(BaseModel):
    title: str | None = None
    year: int | None = None
    ids: TraktIds


class ScrobbleEpisodeIn(BaseModel):
    season: int | None = None
    number: int | None = None
    ids: TraktIds | None = None


class ScrobbleIn(BaseModel):
    movie: ScrobbleMovieIn | None = None
    show: ScrobbleShowIn | None = None
    episode: ScrobbleEpisodeIn | None = None
    progress: float = Field(ge=0.0, le=100.0)
    app_version: str | None = None
    app_date: str | None = None


class OAuthTokenIn(BaseModel):
    code: str | None = None
    refresh_token: str | None = None
    client_id: str
    client_secret: str
    redirect_uri: str | None = None
    grant_type: str = "authorization_code"


class OAuthDeviceCodeIn(BaseModel):
    client_id: str


class OAuthDeviceTokenIn(BaseModel):
    code: str
    client_id: str
    client_secret: str


class OAuthRevokeIn(BaseModel):
    token: str
    client_id: str
    client_secret: str


class OAuthTokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str
    scope: str = "public"
    created_at: int


class OAuthDeviceCodeOut(BaseModel):
    device_code: str
    user_code: str
    verification_url: str
    expires_in: int
    interval: int


class CompatResponse(BaseModel):
    """Helper for arbitrary Trakt-formatted JSON responses."""

    data: Any
