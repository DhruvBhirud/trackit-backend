import time
from collections import OrderedDict
from typing import Any

import httpx

from app.config import get_settings

_HTTP_LIMITS = httpx.Limits(
    max_connections=50,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)
_MAX_CACHE_ENTRIES = 1000

_http_clients: dict[str, httpx.AsyncClient] = {}
_response_cache: OrderedDict[
    tuple[str, str, str, tuple[tuple[str, Any], ...]],
    tuple[float, dict[str, Any]],
] = OrderedDict()


def _get_http_client(base_url: str) -> httpx.AsyncClient:
    client = _http_clients.get(base_url)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            base_url=base_url,
            timeout=15.0,
            limits=_HTTP_LIMITS,
            headers={"Accept": "application/json"},
        )
        _http_clients[base_url] = client
    return client


async def close_tmdb_clients() -> None:
    for client in list(_http_clients.values()):
        if not client.is_closed:
            await client.aclose()
    _http_clients.clear()
    _response_cache.clear()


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

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        cache_ttl: float = 0.0,
    ) -> dict[str, Any]:
        if not self.is_configured:
            raise TMDBNotConfiguredError("TMDB_API_KEY is not configured")

        params_dict = params or {}
        cache_key: tuple[str, str, str, tuple[tuple[str, Any], ...]] | None = None
        now = time.monotonic()
        if cache_ttl > 0:
            frozen_params = tuple(sorted((str(k), str(v)) for k, v in params_dict.items()))
            cache_key = (self.base_url, self.api_key or "", path, frozen_params)
            cached = _response_cache.get(cache_key)
            if cached is not None:
                expires_at, payload = cached
                if now < expires_at:
                    _response_cache.move_to_end(cache_key)
                    return payload
                _response_cache.pop(cache_key, None)

        query = {"api_key": self.api_key, **params_dict}
        client = _get_http_client(self.base_url)
        resp = await client.get(path, params=query)
        if resp.status_code == 404:
            raise TMDBError(f"TMDB resource not found: {path}")
        if resp.status_code >= 400:
            raise TMDBError(f"TMDB error {resp.status_code}: {resp.text}")
        data = resp.json()

        if cache_key is not None and cache_ttl > 0:
            _response_cache[cache_key] = (now + cache_ttl, data)
            _response_cache.move_to_end(cache_key)
            while len(_response_cache) > _MAX_CACHE_ENTRIES:
                _response_cache.popitem(last=False)

        return data

    async def search_multi(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/multi", {"query": query, "page": page}, cache_ttl=180.0)

    async def search_movies(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/movie", {"query": query, "page": page}, cache_ttl=180.0)

    async def search_shows(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get("/search/tv", {"query": query, "page": page}, cache_ttl=180.0)

    async def get_movie(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get(
            f"/movie/{tmdb_id}",
            {"append_to_response": "external_ids"},
            cache_ttl=180.0,
        )

    async def get_show(self, tmdb_id: int) -> dict[str, Any]:
        return await self._get(
            f"/tv/{tmdb_id}",
            {"append_to_response": "external_ids"},
            cache_ttl=180.0,
        )

    async def get_season(self, tmdb_id: int, season_number: int) -> dict[str, Any]:
        return await self._get(f"/tv/{tmdb_id}/season/{season_number}", cache_ttl=180.0)

    async def get_episode_external_ids(
        self, tmdb_id: int, season_number: int, episode_number: int
    ) -> dict[str, Any]:
        return await self._get(
            f"/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}/external_ids",
            cache_ttl=180.0,
        )

    async def find_by_external_id(
        self, external_id: str | int, external_source: str
    ) -> dict[str, Any]:
        return await self._get(
            f"/find/{external_id}",
            {"external_source": external_source},
            cache_ttl=300.0,
        )

    async def trending(
        self, media_type: str, time_window: str = "week", page: int = 1
    ) -> dict[str, Any]:
        return await self._get(
            f"/trending/{media_type}/{time_window}", {"page": page}, cache_ttl=300.0
        )

    async def popular(self, media_type: str, page: int = 1) -> dict[str, Any]:
        return await self._get(f"/{media_type}/popular", {"page": page}, cache_ttl=300.0)

    async def get_genres(self, media_type: str) -> dict[str, Any]:
        return await self._get(f"/genre/{media_type}/list", cache_ttl=21600.0)

    async def search_keywords(self, query: str, page: int = 1) -> dict[str, Any]:
        return await self._get(
            "/search/keyword", {"query": query, "page": page}, cache_ttl=3600.0
        )

    async def discover(
        self, media_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return await self._get(f"/discover/{media_type}", params, cache_ttl=300.0)

    async def get_watch_providers(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        return await self._get(
            f"/{media_type}/{tmdb_id}/watch/providers", cache_ttl=300.0
        )
