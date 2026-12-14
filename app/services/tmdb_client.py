import asyncio
import logging
import time
from collections import OrderedDict
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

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
_inflight_requests: dict[
    tuple[str, str, str, tuple[tuple[str, Any], ...]],
    asyncio.Task[dict[str, Any]],
] = {}


def _is_usable_key(key: str | None) -> bool:
    if not key:
        return False
    cleaned = key.strip()
    return bool(cleaned and cleaned != "your_tmdb_api_key_here")


def _normalize_key(key: str) -> str:
    cleaned = key.strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def _build_auth(key: str, params_dict: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    clean = _normalize_key(key)
    if len(clean) > 40 and "." in clean:
        return dict(params_dict), {"Authorization": f"Bearer {clean}"}
    return {"api_key": clean, **params_dict}, {}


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
    for task in list(_inflight_requests.values()):
        task.cancel()
    _inflight_requests.clear()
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
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        fallback_api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.tmdb_api_key
        self.fallback_api_key = fallback_api_key
        self.base_url = (base_url or settings.tmdb_base_url).rstrip("/")
        self._http_client = http_client

    @property
    def is_configured(self) -> bool:
        return _is_usable_key(self.api_key) or _is_usable_key(self.fallback_api_key)

    def _candidate_keys(self) -> list[str]:
        candidates: list[str] = []
        for raw in (self.api_key, self.fallback_api_key):
            if _is_usable_key(raw):
                norm = _normalize_key(raw or "")
                if norm and norm not in candidates:
                    candidates.append(norm)
        return candidates

    async def _fetch_tmdb(
        self,
        key: str,
        path: str,
        params_dict: dict[str, Any],
        cache_key: tuple[str, str, str, tuple[tuple[str, Any], ...]] | None,
        cache_ttl: float,
    ) -> dict[str, Any]:
        query, auth_headers = _build_auth(key, params_dict)
        client = self._http_client or _get_http_client(self.base_url)
        try:
            resp = await client.get(path, params=query, headers=auth_headers)
        except httpx.HTTPError as exc:
            raise TMDBError(f"TMDB network error: {exc}") from exc

        if resp.status_code == 404:
            raise TMDBError(f"TMDB resource not found: {path}")
        if resp.status_code >= 400:
            raise TMDBError(f"TMDB error {resp.status_code}: {resp.text}")
        data = resp.json()

        if cache_key is not None and cache_ttl > 0:
            _response_cache[cache_key] = (time.monotonic() + cache_ttl, data)
            _response_cache.move_to_end(cache_key)
            while len(_response_cache) > _MAX_CACHE_ENTRIES:
                _response_cache.popitem(last=False)

        return data

    async def _request_once(
        self,
        key: str,
        path: str,
        params_dict: dict[str, Any],
        *,
        cache_ttl: float = 0.0,
    ) -> dict[str, Any]:
        cache_key: tuple[str, str, str, tuple[tuple[str, Any], ...]] | None = None
        now = time.monotonic()
        if cache_ttl > 0:
            frozen_params = tuple(sorted((str(k), str(v)) for k, v in params_dict.items()))
            cache_key = (self.base_url, key, path, frozen_params)
            cached = _response_cache.get(cache_key)
            if cached is not None:
                expires_at, payload = cached
                if now < expires_at:
                    _response_cache.move_to_end(cache_key)
                    return payload
                _response_cache.pop(cache_key, None)

        if cache_key is not None and self._http_client is None:
            inflight = _inflight_requests.get(cache_key)
            if inflight is None:
                inflight = asyncio.create_task(
                    self._fetch_tmdb(key, path, params_dict, cache_key, cache_ttl)
                )
                _inflight_requests[cache_key] = inflight
            try:
                return await asyncio.shield(inflight)
            finally:
                if inflight.done() and _inflight_requests.get(cache_key) is inflight:
                    _inflight_requests.pop(cache_key, None)

        return await self._fetch_tmdb(key, path, params_dict, cache_key, cache_ttl)

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        cache_ttl: float = 0.0,
    ) -> dict[str, Any]:
        candidates = self._candidate_keys()
        if not candidates:
            raise TMDBNotConfiguredError("TMDB_API_KEY is not configured")

        params_dict = params or {}
        for idx, key in enumerate(candidates):
            has_fallback = idx + 1 < len(candidates)
            try:
                return await self._request_once(
                    key, path, params_dict, cache_ttl=cache_ttl
                )
            except TMDBError as exc:
                if has_fallback and not str(exc).startswith("TMDB resource not found:"):
                    logger.warning(
                        "Primary TMDB API key failed for %s (%s); falling back to default key.",
                        path,
                        exc,
                    )
                    continue
                raise

        raise TMDBNotConfiguredError("TMDB_API_KEY is not configured")

    async def test_credentials(self) -> tuple[bool, str]:
        """Validate this client's primary key without falling back to the server default."""
        if not _is_usable_key(self.api_key):
            return False, "No TMDB API key provided."
        key = _normalize_key(self.api_key or "")
        try:
            await self._request_once(key, "/genre/movie/list", {}, cache_ttl=0.0)
            return True, "TMDB API key verified successfully."
        except TMDBError as exc:
            return False, str(exc)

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

    async def get_watch_provider_catalog(
        self, media_type: str = "movie", watch_region: str = "US"
    ) -> dict[str, Any]:
        return await self._get(
            f"/watch/providers/{media_type}",
            {"watch_region": watch_region.upper()},
            cache_ttl=21600.0,
        )

    async def get_title_extras(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        """Fetch credits, videos, recommendations, and maturity metadata (cached 30 min)."""
        append = (
            "aggregate_credits,credits,videos,recommendations,similar,content_ratings,keywords"
            if media_type == "tv"
            else "credits,videos,recommendations,similar,release_dates,keywords"
        )
        return await self._get(
            f"/{media_type}/{tmdb_id}",
            {"append_to_response": append},
            cache_ttl=1800.0,
        )
