# trackit-backend

FastAPI + SQLAlchemy 2.0 + PostgreSQL backend for **TrackIT**, providing both the first-party application API (`/api/v1/*`) and a Trakt v2-compatible public API mounted at the root (`/oauth/*`, `/sync/*`, `/scrobble/*`, `/shows/*`, `/movies/*`, `/search/*`, `/users/*`, `/calendars/*`).

## Quick Start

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

   Set `DATABASE_URL`, `REDIS_URL`, `TMDB_API_KEY`, and `SECRET_KEY`.

4. Start Postgres & Redis (or use Docker Compose):

   ```bash
   docker compose up -d
   ```

5. Run migrations and start the API server:

   ```bash
   alembic upgrade head
   uvicorn app.main:app --reload
   ```

   OpenAPI docs are available at `http://localhost:8000/docs` and `http://localhost:8000/openapi.json`.

## Migrating Local Data to NeonDB

To move all local PostgreSQL data (users, imported catalog, watch history, progress, watchlist, ratings, OAuth apps) to NeonDB, set `NEON_DATABASE_URL` in `.env` and run:

```powershell
.\.venv\Scripts\python.exe -m scripts.migrate_to_neondb
```

If NeonDB already has rows and you want to overwrite them cleanly, pass `--truncate`.
Then update `DATABASE_URL` in `.env` (or your deployment environment) to your NeonDB URL.

## Tests & Linting

```bash
ruff check .
pytest -v
```
