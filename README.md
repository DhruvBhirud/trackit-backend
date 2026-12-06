# trackit-backend

FastAPI + SQLAlchemy 2.0 + PostgreSQL backend for **TrackIT**, providing both the first-party application API (`/api/v1/*`) and a Trakt v2-compatible public API mounted at the root (`/oauth/*`, `/sync/*`, `/scrobble/*`, `/shows/*`, `/movies/*`, `/search/*`, `/users/*`, `/calendars/*`).

## Tech Stack & Infrastructure

| Layer | Technology |
|---|---|
| **Hosting** | **Vercel** (API deployment), **GitHub Actions** (CI) |
| **Database** | **PostgreSQL** hosted on **NeonDB** (with `asyncpg` + SSL URL normalization) |
| **ORM & Migrations** | **SQLAlchemy 2.0** (async engine) + **Alembic** |
| **Cache & Rate Limiting** | **Redis** hosted on **Upstash** (`redis.asyncio` + `slowapi`) |
| **API Framework** | **FastAPI**, **Uvicorn**, **Pydantic v2**, **pydantic-settings** |
| **External Media Data** | **TMDB API v3** via **httpx** (`AsyncClient`) |
| **Auth & OAuth 2.0** | **python-jose** (JWT), **bcrypt**, custom OAuth 2.0 auth code & device code flows (`Authlib`) |
| **Background Jobs** | **Celery** (periodic catalog resync task) + `asyncio` TV Time import job runner |
| **Uploads** | **python-multipart** (TV Time CSV/ZIP & JSON restore uploads) |
| **Testing & Linting** | **pytest**, **pytest-asyncio**, **aiosqlite**, **ruff** |

## Key Features

- **First-Party App API (`/api/v1/*`)**:
  - JWT auth (`/api/v1/auth/*`) and OAuth app management (`/api/v1/auth/oauth-apps`, consent & device activation)
  - TMDB search, trending/popular discovery, and get-or-fetch import (`/api/v1/catalog/*`)
  - Episode/season/show/movie watch tracking, aired-episode progress %, Up Next, watchlist, ratings (`/api/v1/tracking/*`), and user stats (`/api/v1/stats/me`)
  - Paginated endpoints (`PaginatedOut`) with search (`q`) and status filters
  - **Backup & Restore (`/api/v1/backup/*`)**: TV Time CSV/ZIP import with deduplication & live job progress + lossless TrackIT JSON export/restore
- **Trakt v2-Compatible Public API (`/`)**:
  - `trakt-api-version: 2`, `trakt-api-key` client lookup, Bearer OAuth2 auth, `X-Pagination-*`, `X-Ratelimit`, and ISO 8601 UTC millisecond timestamps
  - OAuth 2.0 authorization code, refresh, revoke, and device polling flows (`/oauth/*`)
  - Sync history/watched/watchlist/ratings/playback/last_activities (`/sync/*`), scrobble with 80% rule & Redis dedup (`/scrobble/*`), ID lookup (`/search/{id_type}/{id}`), metadata & show progress (`/shows/*`, `/movies/*`, `/users/*`, `/calendars/*`)

## Project Layout

```text
app/
  compat/             # Trakt v2-compatible routers, deps, ID resolution, pagination, rate limit
  routers/            # First-party /api/v1/* routers (auth, catalog, tracking, stats, backup)
  services/           # Shared business logic (auth, catalog, TMDB client, tracking, backup)
  config.py           # Pydantic BaseSettings (.env)
  database.py         # Async SQLAlchemy engine (NeonDB SSL normalization) & Redis client
  models.py           # SQLAlchemy 2.0 ORM models
  schemas.py          # Pydantic v2 schemas & PaginatedOut
  tasks.py            # Celery periodic catalog resync task
  main.py             # FastAPI app & CORS configuration
alembic/              # Async Alembic migrations
scripts/              # Local-to-NeonDB migration script (migrate_to_neondb.py)
tests/                # pytest + httpx.AsyncClient test suite
```

## Quick Start (Local)

1. Create and activate a virtual environment:

   ```bash
   python -m venv .venv
   # Windows
   .venv\Scripts\activate
   # macOS/Linux
   source .venv/bin/activate
   ```

2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Configure environment variables:

   ```bash
   cp .env.example .env
   ```

4. Start local Postgres & Redis (or use Docker Compose):

   ```bash
   docker compose up -d
   ```

5. Run migrations and start the API server:

   ```bash
   alembic upgrade head
   uvicorn app.main:app --reload
   ```

   Swagger UI and OpenAPI schema are available at `http://localhost:8000/docs` and `http://localhost:8000/openapi.json`.

## Environment Variables

| Variable | Description |
|---|---|
| `DATABASE_URL` | PostgreSQL URL (local Postgres or NeonDB pooled URL in production) |
| `NEON_DATABASE_URL` | Target NeonDB URL used only when running `scripts.migrate_to_neondb` locally |
| `REDIS_URL` | Redis connection URL (local Redis or Upstash `rediss://...` in production) |
| `CELERY_BROKER_URL` | Celery broker URL (local/container deployments only; unused on Vercel Serverless) |
| `CELERY_RESULT_BACKEND` | Celery result backend URL (local/container deployments only) |
| `TMDB_API_KEY` | TMDB v3 API key (kept backend-only) |
| `SECRET_KEY` | Secret key for signing first-party JWT tokens |
| `CORS_ORIGINS` | Comma-separated allowed frontend origins (e.g. `https://your-frontend.vercel.app`) |
| `APP_BASE_URL` | Public URL of this backend |
| `FRONTEND_BASE_URL` | Public URL of `trackit-frontend` (for OAuth consent & device activation redirects) |

## Migrating Local Data to NeonDB

Set `NEON_DATABASE_URL` in `.env` and run:

```powershell
.\.venv\Scripts\python.exe -m scripts.migrate_to_neondb
```

This runs `alembic upgrade head` on NeonDB, copies all tables in foreign-key order, resets PostgreSQL `id` sequences, and verifies source vs. target row counts. Pass `--truncate` to overwrite existing rows on NeonDB.

## Deploying on Vercel

1. Deploy `trackit-backend` first with `DATABASE_URL` (NeonDB pooled `-pooler` URL), `REDIS_URL` (Upstash), `TMDB_API_KEY`, and `SECRET_KEY`.
2. Deploy `trackit-frontend` pointing to the backend URL, then set `CORS_ORIGINS`, `APP_BASE_URL`, and `FRONTEND_BASE_URL` on `trackit-backend`.
3. Note: Vercel Serverless does not run Celery workers or long-lived in-memory background tasks; periodic Celery tasks (`app/tasks.py`) and large TV Time CSV imports are best run locally against NeonDB or on a persistent container host.

## Tests & Linting

```bash
ruff check .
pytest -v
```
