from typing import Any

import httpx

from app.config import get_settings


class TMDBError(Exception):
    """Raised when a TMDB API request fails."""


class TMDBNotConfiguredError(TMDBError):
    """Raised when TMDB_API_KEY is missing or unconfigured."""


class TMDBClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.tmdb_api_key
        self.base_url = (base_url or settings.tmdb_base_url).rstrip("/")

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key != "your_tmdb_api_key_here")

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.is_configured:
            raise TMDBNotConfiguredError("TMDB_API_KEY is not configured")
        query = {"api_key": self.api_key, **(params or {})}
        async with httpx.AsyncClient(base_url=self.base_url, timeout=15.0) as client:
            resp = await client.get(path, params=query)
        if resp.status_code == 404:
            raise TMDBError(f"TMDB resource not found: {path}")
        if resp.status_code >= 400:
            raise TMDBError(f"TMDB error {resp.status_code}: {resp.text}")
        return resp.json()

    async def search_multi(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/multi", {"query": query, "page": page})

    async def search_movies(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/movie", {"query": query, "page": page})

    async def search_shows(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/tv", {"query": query, "page": page})

    async def get_movie(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get(f"/movie/{tmdb_id}", {"append_to_response": "external_ids"})

    async def get_show(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get(f"/tv/{tmdb_id}", {"append_to_response": "external_ids"})

    async def get_season(self, tmdb_id: int, season_number: int) -> dict[str, Any]:
        return await self._get(f"/tv/{tmdb_id}/season/{season_number}")

    async def get_episode_external_ids(
        self, tmdb_id: int, season_number: int, episode_number: int
    ) -> dict[str, Any]:
        return await self._get(
            f"/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}/external_ids"
        )

    async def find_by_external_id(
        self, external_id: str | int, external_source: str
    ) -> dict[str, Any]:
        return await self._get(
            f"/find/{external_id}", {"external_source": external_source}
        )

    async def trending(
        self, media_type: str, time_window: str = "week", page: int = 1
    ) -> dict[str, Any]:
        return await self._get(f"/trending/{media_type}/{time_window}", {"page": page})

    async def popular(self, media_type: str, page: int = 1) -> dict[str, Any]:
        return await self._get(f"/{media_type}/popular", {"page": page})

    async def get_genres(self, media_type: str) -> dict[str, Any]:
        return await self._get(f"/genre/{media_type}/list")

    async def search_keywords(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/keyword", {"query": query, "page": page})

    async def discover(
        self, media_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._get(f"/discover/{media_type}", params)

    async def get_watch_providers(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        return await self._get(f"/{media_type}/{tmdb_id}/watch/providers")
