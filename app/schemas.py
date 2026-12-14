import math
from datetime import date, datetime
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

T = TypeVar("T")


class PaginatedOut(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    limit: int
    pages: int
    has_next: bool
    has_prev: bool


def build_paginated(items: list[T], *, total: int, page: int, limit: int) -> PaginatedOut[T]:
    pages = math.ceil(total / limit) if total > 0 else 0
    return PaginatedOut[T](
        items=items,
        total=total,
        page=page,
        limit=limit,
        pages=pages,
        has_next=page < pages,
        has_prev=page > 1 and pages > 0,
    )


class UserRegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: str = ""
    timezone: str = "UTC"

    @field_validator("username", "email", "display_name", "timezone", mode="before")
    @classmethod
    def _strip_text_fields(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Password cannot be empty or spaces only")
        if value != value.strip():
            raise ValueError("Password cannot start or end with spaces")
        return value


class UserLoginIn(BaseModel):
    identifier: str = Field(min_length=1, max_length=255)  # username or email
    password: str = Field(min_length=1, max_length=128)

    @field_validator("identifier", mode="before")
    @classmethod
    def _strip_identifier(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("Username or email cannot be empty")
            return stripped
        return value

    @field_validator("password")
    @classmethod
    def _validate_login_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Password cannot be empty or spaces only")
        return value


class StreamingSubscriptionItem(BaseModel):
    provider_id: int = Field(ge=1)
    provider_name: str = Field(min_length=1, max_length=120)
    logo_path: str = Field(default="", max_length=255)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: EmailStr
    display_name: str
    timezone: str
    date_format: str
    is_private: bool = False
    notify_new_episodes: bool = True
    notify_movie_releases: bool = True
    watch_region: str = "US"
    streaming_subscriptions: list[StreamingSubscriptionItem] = []
    has_custom_tmdb_api_key: bool = False
    tmdb_api_key_masked: str | None = None
    created_at: datetime


class UserProfileUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    is_private: bool | None = None
    notify_new_episodes: bool | None = None
    notify_movie_releases: bool | None = None
    watch_region: str | None = Field(
        default=None, min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"
    )
    streaming_subscriptions: list[StreamingSubscriptionItem] | None = None
    tmdb_api_key: str | None = Field(default=None, max_length=512)

    @field_validator("tmdb_api_key", mode="before")
    @classmethod
    def _clean_tmdb_api_key(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.lower().startswith("bearer "):
                stripped = stripped[7:].strip()
            return stripped or None
        return value


class TMDBKeyTestIn(BaseModel):
    api_key: str | None = Field(default=None, max_length=512)


class TMDBKeyTestOut(BaseModel):
    valid: bool
    detail: str


class AuthTokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class OAuthClientCreateIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = ""
    redirect_uris: list[str] = Field(min_length=1)


class OAuthClientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    client_id: str
    name: str
    description: str
    redirect_uris: list[str]
    created_at: datetime


class OAuthClientCreatedOut(OAuthClientOut):
    client_secret: str


class MovieOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tmdb_id: int
    imdb_id: str | None
    tvdb_id: int | None
    slug: str
    title: str
    year: int | None
    overview: str
    poster_path: str
    backdrop_path: str
    runtime: int | None
    release_date: date | None
    last_synced_at: datetime


class EpisodeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tmdb_episode_id: int | None
    imdb_id: str | None
    tvdb_id: int | None
    season_number: int
    episode_number: int
    name: str
    overview: str
    air_date: date | None
    runtime: int | None
    still_path: str


class SeasonOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tmdb_season_number: int
    name: str
    overview: str
    poster_path: str
    episode_count: int
    air_date: date | None
    episodes: list[EpisodeOut] = []


class ShowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tmdb_id: int
    imdb_id: str | None
    tvdb_id: int | None
    slug: str
    name: str
    year: int | None
    overview: str
    poster_path: str
    backdrop_path: str
    status: str
    total_episodes: int
    runtime: int | None
    first_air_date: date | None
    last_synced_at: datetime


class CastMemberOut(BaseModel):
    id: int
    name: str
    character: str = ""
    profile_path: str = ""


class CrewMemberOut(BaseModel):
    id: int
    name: str
    job: str = ""
    department: str = ""
    profile_path: str = ""


class TrailerVideoOut(BaseModel):
    id: str
    name: str
    site: str
    key: str
    type: str = ""
    official: bool = False
    url: str


class SuitabilityWarningOut(BaseModel):
    category: str
    label: str
    severity: str = "moderate"  # "mild" | "moderate" | "severe"
    source: str = "tmdb"  # "dtdd" | "tmdb"
    yes_votes: int = 0
    no_votes: int = 0


class ContentSuitabilityOut(BaseModel):
    verdict: str = "unknown"  # "safe" | "caution" | "unsafe" | "unknown"
    verdict_label: str = "Not Rated Yet"
    certification: str | None = None
    certification_country: str = "US"
    safe_with_parents: bool | None = None
    warnings: list[SuitabilityWarningOut] = []
    sources: list[str] = []


class MovieDetailOut(MovieOut):
    cast: list[CastMemberOut] = []
    crew: list[CrewMemberOut] = []
    trailers: list[TrailerVideoOut] = []
    similar: list["SearchResultItem"] = []


class ShowDetailOut(ShowOut):
    seasons: list[SeasonOut] = []
    cast: list[CastMemberOut] = []
    crew: list[CrewMemberOut] = []
    trailers: list[TrailerVideoOut] = []
    similar: list["SearchResultItem"] = []


class ShowProgressOut(BaseModel):
    show_id: int
    episodes_watched: int
    aired_episodes: int
    total_episodes: int
    progress_percent: float
    status: str
    hidden: bool = False
    last_watched_at: datetime | None
    next_episode: EpisodeOut | None = None
    watched_episode_ids: list[int] = []
    episode_plays: dict[int, int] = {}
    watchlist_id: int | None = None
    rating: int | None = None


class ShowHiddenOut(BaseModel):
    show_id: int
    hidden: bool
    status: str


class CalendarEpisodeItemOut(BaseModel):
    item_type: str = "episode"
    air_date: date
    watched: bool = False
    show: ShowOut
    episode: EpisodeOut


class CalendarMovieItemOut(BaseModel):
    item_type: str = "movie"
    release_date: date
    watched: bool = False
    movie: MovieOut


class CalendarDayGroupOut(BaseModel):
    date: date
    episodes: list[CalendarEpisodeItemOut] = []
    movies: list[CalendarMovieItemOut] = []


class CalendarOut(BaseModel):
    start_date: date
    end_date: date
    days: int
    total_episodes: int
    total_movies: int
    feed_path: str
    dates: list[CalendarDayGroupOut]


class MyShowItemOut(BaseModel):
    show: ShowOut
    progress: ShowProgressOut


class MyMovieItemOut(BaseModel):
    movie: MovieOut
    plays: int
    last_watched_at: datetime
    rating: int | None = None
    watchlist_id: int | None = None


class WatchEpisodeIn(BaseModel):
    watched_at: datetime | None = None
    mark_previous_in_season: bool = False
    mark_previous_seasons: bool = False


class WatchSeasonIn(BaseModel):
    watched_at: datetime | None = None
    rewatch: bool = False


class WatchMovieIn(BaseModel):
    watched_at: datetime | None = None


class WatchShowIn(BaseModel):
    watched_at: datetime | None = None
    rewatch: bool = False


class HistoryEntryUpdateIn(BaseModel):
    watched_at: datetime


class WatchHistoryItemOut(BaseModel):
    id: int
    item_type: str
    watched_at: datetime
    action: str
    movie: MovieOut | None = None
    show: ShowOut | None = None
    episode: EpisodeOut | None = None


class CustomListCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    is_public: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("List name cannot be blank")
        return cleaned


class CustomListUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    is_public: bool | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("List name cannot be blank")
        return cleaned


class CustomListItemAddIn(BaseModel):
    item_type: str = Field(pattern=r"^(movie|show)$")
    item_id: int
    notes: str | None = Field(default=None, max_length=500)


class CustomListReorderIn(BaseModel):
    item_ids: list[int] = Field(min_length=1)


class CustomListItemOut(BaseModel):
    id: int
    list_id: int
    item_type: str
    position: int
    notes: str | None = None
    added_at: datetime
    movie: MovieOut | None = None
    show: ShowOut | None = None


class CustomListSummaryOut(BaseModel):
    id: int
    user_id: int
    owner_username: str
    name: str
    description: str
    is_public: bool
    items_count: int
    created_at: datetime
    updated_at: datetime
    contains_item: bool = False
    preview_posters: list[str] = []


class CustomListDetailOut(CustomListSummaryOut):
    items: list[CustomListItemOut] = []


class WatchlistAddIn(BaseModel):
    item_type: str = Field(pattern=r"^(movie|show|season|episode)$")
    item_id: int
    notes: str | None = None


class WatchlistItemOut(BaseModel):
    id: int
    item_type: str
    rank: int
    listed_at: datetime
    notes: str | None
    movie: MovieOut | None = None
    show: ShowOut | None = None


class RatingIn(BaseModel):
    item_type: str = Field(pattern=r"^(movie|show|season|episode)$")
    item_id: int
    rating: int = Field(ge=1, le=10)


class RatingOut(BaseModel):
    id: int
    item_type: str
    rating: int
    rated_at: datetime
    movie_id: int | None = None
    show_id: int | None = None
    season_id: int | None = None
    episode_id: int | None = None


class SearchResultItem(BaseModel):
    media_type: str  # "movie" | "tv"
    tmdb_id: int
    title: str
    year: int | None = None
    release_date: date | None = None
    overview: str = ""
    poster_path: str = ""
    local_id: int | None = None
    watchlist_id: int | None = None
    watched: bool = False
    plays: int = 0
    episodes_watched: int = 0
    aired_episodes: int = 0
    progress_percent: float = 0.0
    watch_status: str | None = None


class GenreOut(BaseModel):
    id: int
    name: str


class CatalogGenresOut(BaseModel):
    movie: list[GenreOut]
    tv: list[GenreOut]


class MonthlyWatchStatOut(BaseModel):
    month: str  # "YYYY-MM"
    label: str
    watch_minutes: int = 0
    movies_count: int = 0
    episodes_count: int = 0


class NamedStatBucketOut(BaseModel):
    name: str
    count: int = 0
    watch_minutes: int = 0


class YearInReviewTopItemOut(BaseModel):
    item_type: str  # "movie" | "show"
    title: str
    poster_path: str = ""
    plays: int = 0
    watch_minutes: int = 0
    local_id: int


class UserStatsOut(BaseModel):
    movies_watched: int
    episodes_watched: int
    shows_watching: int
    shows_completed: int
    total_watch_minutes: int
    ratings_count: int
    watchlist_count: int
    available_years: list[int] = []
    monthly_watch_time: list[MonthlyWatchStatOut] = []
    top_genres: list[NamedStatBucketOut] = []
    release_decades: list[NamedStatBucketOut] = []


class YearlyStatsOut(BaseModel):
    year: int
    available_years: list[int] = []
    total_watch_minutes: int = 0
    movies_watched: int = 0
    episodes_watched: int = 0
    unique_shows_watched: int = 0
    active_days: int = 0
    longest_streak_days: int = 0
    top_month: MonthlyWatchStatOut | None = None
    monthly_watch_time: list[MonthlyWatchStatOut] = []
    top_genres: list[NamedStatBucketOut] = []
    release_decades: list[NamedStatBucketOut] = []
    top_movies: list[YearInReviewTopItemOut] = []
    top_shows: list[YearInReviewTopItemOut] = []


class WatchProviderItemOut(BaseModel):
    provider_id: int
    provider_name: str
    logo_path: str = ""
    display_priority: int = 0


class WatchProvidersOut(BaseModel):
    tmdb_id: int
    media_type: str  # "movie" | "tv"
    region: str
    link: str | None = None
    available_regions: list[str] = []
    flatrate: list[WatchProviderItemOut] = []
    free: list[WatchProviderItemOut] = []
    ads: list[WatchProviderItemOut] = []
    rent: list[WatchProviderItemOut] = []
    buy: list[WatchProviderItemOut] = []


class CommunityUserSummaryOut(BaseModel):
    id: int
    username: str
    display_name: str
    created_at: datetime
    is_private: bool = False
    can_view_library: bool = True
    followers_count: int = 0
    following_count: int = 0
    is_following: bool = False
    follow_requested: bool = False
    follows_you: bool = False
    incoming_request_pending: bool = False
    movies_watched: int = 0
    episodes_watched: int = 0
    shows_watching: int = 0
    shows_completed: int = 0
    watchlist_count: int = 0


class FollowStatusOut(BaseModel):
    username: str
    status: str  # "none" | "pending" | "accepted"
    following: bool
    requested: bool
    followers_count: int
    following_count: int


class RemoveFollowerOut(BaseModel):
    username: str
    removed: bool
    followers_count: int
    following_count: int


class NotificationOut(BaseModel):
    id: int
    # "new_follower" | "follow_request" | "follow_request_accepted"
    # | "episode_aired" | "movie_released"
    type: str
    is_read: bool
    created_at: datetime
    actor: CommunityUserSummaryOut | None = None
    show: ShowOut | None = None
    episode: EpisodeOut | None = None
    movie: MovieOut | None = None
    release_date: date | None = None


class NotificationPageOut(PaginatedOut[NotificationOut]):
    unread_count: int = 0
    pending_requests_count: int = 0


class UnreadCountsOut(BaseModel):
    unread_count: int = 0
    pending_requests_count: int = 0


class ReleaseSyncOut(BaseModel):
    created: int = 0
    unread_count: int = 0
    pending_requests_count: int = 0


class PublicUserShowOut(BaseModel):
    show: ShowOut
    episodes_watched: int
    aired_episodes: int
    progress_percent: float
    status: str
    last_watched_at: datetime | None
    rating: int | None = None


class PublicUserMovieOut(BaseModel):
    movie: MovieOut
    plays: int
    last_watched_at: datetime
    rating: int | None = None


class CommunityActorOut(BaseModel):
    id: int
    username: str
    display_name: str


class CommunityFeedItemOut(BaseModel):
    activity_type: str  # watched_movie | watched_episode | want_to_watch_movie | want_to_watch_show
    timestamp: datetime
    user: CommunityActorOut
    movie: MovieOut | None = None
    show: ShowOut | None = None
    episode: EpisodeOut | None = None
