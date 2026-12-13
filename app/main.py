from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from slowapi.errors import RateLimitExceeded

from app.compat.rate_limit import limiter, rate_limit_exceeded_handler
from app.compat.routers import (
    calendars as compat_calendars,
)
from app.compat.routers import (
    movies as compat_movies,
)
from app.compat.routers import (
    oauth as compat_oauth,
)
from app.compat.routers import (
    scrobble as compat_scrobble,
)
from app.compat.routers import (
    search as compat_search,
)
from app.compat.routers import (
    shows as compat_shows,
)
from app.compat.routers import (
    sync as compat_sync,
)
from app.compat.routers import (
    users as compat_users,
)
from app.config import get_settings
from app.database import close_connections, ensure_runtime_schema
from app.routers import auth, backup, calendar, catalog, community, lists, stats, tracking

settings = get_settings()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await ensure_runtime_schema()
    yield
    await close_connections()


app = FastAPI(
    title="TrackIT API",
    version="0.1.0",
    description="TrackIT TV & Movie tracker API with Trakt v2 compatible endpoints",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-Pagination-Page",
        "X-Pagination-Limit",
        "X-Pagination-Page-Count",
        "X-Pagination-Item-Count",
        "X-Ratelimit",
        "Retry-After",
    ],
)


@app.get("/", tags=["health"])
async def root() -> dict[str, str]:
    return {"name": "TrackIT API", "status": "ok", "docs": "/docs"}


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


# First-party application API (/api/v1/*)
app.include_router(auth.router)
app.include_router(backup.router)
app.include_router(calendar.router)
app.include_router(catalog.router)
app.include_router(community.router)
app.include_router(lists.router)
app.include_router(tracking.router)
app.include_router(stats.router)

# Trakt-compatible public API (mounted at root)
app.include_router(compat_oauth.router)
app.include_router(compat_sync.router)
app.include_router(compat_scrobble.router)
app.include_router(compat_users.router)
app.include_router(compat_movies.router)
app.include_router(compat_shows.router)
app.include_router(compat_search.router)
app.include_router(compat_calendars.router)
