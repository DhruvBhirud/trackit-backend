import json
import logging
import time
from collections import OrderedDict
from typing import Any

import httpx

from app.config import get_settings
from app.database import get_redis
from app.schemas import ContentSuitabilityOut, SuitabilityWarningOut

logger = logging.getLogger(__name__)

_DTDD_CACHE_TTL_SECONDS = 60 * 60 * 24  # 24 hours
_DTDD_LOCAL_CACHE_MAX = 512
_dtdd_media_id_cache: OrderedDict[str, tuple[float, int | None]] = OrderedDict()
_dtdd_local_cache: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()

# Maturity tiers grouped across common US & international rating systems
_ADULT_CERTS = {
    "NC-17",
    "X",
    "XXX",
    "18",
    "18+",
    "R18",
    "R18+",
    "A",
    "TV-MA",
    "AO",
    "ADULTS ONLY",
}
_RESTRICTED_CERTS = {"R", "15", "16", "MA15+", "MA 15+", "UA 16+", "U/A 16+"}
_CAUTION_CERTS = {"PG-13", "TV-14", "12", "12A", "M", "UA", "U/A", "UA 13+", "U/A 13+"}
_SAFE_CERTS = {"G", "PG", "U", "E", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "ALL", "0"}

_TMDB_KEYWORD_RULES: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "sex_nudity",
        "Sex & Nudity",
        "severe",
        (
            "nudity",
            "female nudity",
            "male nudity",
            "full frontal",
            "sex scene",
            "sexual content",
            "erotic",
            "erotica",
            "softcore",
            "orgy",
            "brothel",
            "prostitute",
            "stripper",
            "bdsm",
            "incest",
        ),
    ),
    (
        "disturbing",
        "Disturbing / Sensitive Themes",
        "severe",
        ("sexual assault", "rape", "suicide", "self-harm", "child abuse"),
    ),
    (
        "violence_gore",
        "Gore & Intense Violence",
        "moderate",
        ("gore", "splatter", "torture", "dismemberment", "decapitation", "slasher", "bloodbath"),
    ),
    (
        "substances",
        "Drugs & Alcohol",
        "mild",
        ("drug abuse", "cocaine", "heroin", "methamphetamine", "drug addiction"),
    ),
    (
        "profanity",
        "Strong Language",
        "mild",
        ("profanity", "strong language"),
    ),
]

_DTDD_TOPIC_RULES: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "sex_nudity",
        "Sex & Nudity",
        "severe",
        ("nudity", "sex scene", "explicit sex", "sexual content", "full frontal"),
    ),
    (
        "disturbing",
        "Sexual Violence / Self-Harm",
        "severe",
        ("sexual assault", "rape", "non-consensual", "suicide", "self harm", "self-harm"),
    ),
    (
        "violence_gore",
        "Gore & Graphic Violence",
        "moderate",
        ("gore", "graphic violence", "torture", "body horror", "blood and guts"),
    ),
    (
        "animal_harm",
        "Animal Harm",
        "moderate",
        ("dog die", "animal die", "pet die", "animal abuse", "cat die"),
    ),
    (
        "jump_scares",
        "Jump Scares",
        "mild",
        ("jump scare",),
    ),
    (
        "flashing",
        "Flashing / Strobing Lights",
        "mild",
        ("flashing light", "strobe", "seizure"),
    ),
    (
        "substances",
        "Drug & Alcohol Abuse",
        "mild",
        ("drug", "addiction", "alcoholism", "overdose"),
    ),
    (
        "profanity",
        "Heavy Profanity",
        "mild",
        ("swearing", "profanity", "f-word", "slur"),
    ),
]

_SEVERITY_RANK = {"mild": 1, "moderate": 2, "severe": 3}


def clear_dtdd_caches() -> None:
    """Clear in-process DTDD caches (used by tests)."""
    _dtdd_media_id_cache.clear()
    _dtdd_local_cache.clear()


def extract_tmdb_certification(
    media_type: str,
    raw: dict[str, Any],
    *,
    region: str = "US",
) -> tuple[str | None, str]:
    """Extract regional certification from TMDB ``release_dates`` or ``content_ratings``."""
    target_region = (region or "US").strip().upper() or "US"
    fallback_order = [target_region]
    if target_region != "US":
        fallback_order.append("US")

    if media_type == "tv":
        entries = (raw.get("content_ratings") or {}).get("results") or []
        by_country: dict[str, str] = {}
        for row in entries:
            if not isinstance(row, dict):
                continue
            iso = str(row.get("iso_3166_1") or "").strip().upper()
            rating = str(row.get("rating") or "").strip()
            if iso and rating:
                by_country[iso] = rating
        for code in fallback_order:
            if code in by_country:
                return by_country[code], code
        if by_country:
            first_code = next(iter(by_country))
            return by_country[first_code], first_code
        return None, target_region

    entries = (raw.get("release_dates") or {}).get("results") or []
    by_movie_country: dict[str, str] = {}
    for row in entries:
        if not isinstance(row, dict):
            continue
        iso = str(row.get("iso_3166_1") or "").strip().upper()
        if not iso:
            continue
        best_cert = ""
        best_priority = 99
        for rel in row.get("release_dates") or []:
            if not isinstance(rel, dict):
                continue
            cert = str(rel.get("certification") or "").strip()
            if not cert:
                continue
            rel_type = int(rel.get("type") or 99)
            prio_map = {3: 0, 4: 1, 5: 2, 2: 3, 1: 4, 6: 5}
            prio = prio_map.get(rel_type, 10)
            if prio < best_priority:
                best_priority = prio
                best_cert = cert
        if best_cert:
            by_movie_country[iso] = best_cert

    for code in fallback_order:
        if code in by_movie_country:
            return by_movie_country[code], code
    if by_movie_country:
        first_code = next(iter(by_movie_country))
        return by_movie_country[first_code], first_code
    return None, target_region


def extract_tmdb_keyword_warnings(
    media_type: str, raw: dict[str, Any]
) -> list[SuitabilityWarningOut]:
    kw_block = raw.get("keywords") or {}
    kw_rows = kw_block.get("results") if media_type == "tv" else kw_block.get("keywords")
    if not isinstance(kw_rows, list):
        return []

    names = [
        str(k.get("name") or "").strip().lower()
        for k in kw_rows
        if isinstance(k, dict) and k.get("name")
    ]
    if not names:
        return []

    warnings: list[SuitabilityWarningOut] = []
    seen_cats: set[str] = set()
    for category, label, severity, needles in _TMDB_KEYWORD_RULES:
        if category in seen_cats:
            continue
        if any(needle in name for name in names for needle in needles):
            seen_cats.add(category)
            warnings.append(
                SuitabilityWarningOut(
                    category=category,
                    label=label,
                    severity=severity,
                    source="tmdb",
                )
            )
    return warnings


def _dtdd_stats_cache_key(
    imdb_id: str, season: int | None, episode: int | None
) -> str:
    if season is not None and episode is not None:
        return f"trackit:dtdd:v1:{imdb_id}:s{season}:e{episode}"
    return f"trackit:dtdd:v1:{imdb_id}:title"


async def _get_cached_dtdd_media_id(imdb_id: str) -> tuple[bool, int | None]:
    cache_key = f"trackit:dtdd:media_id:{imdb_id}"
    now = time.monotonic()
    local = _dtdd_media_id_cache.get(cache_key)
    if local is not None:
        exp, mid = local
        if now < exp:
            _dtdd_media_id_cache.move_to_end(cache_key)
            return True, mid
        _dtdd_media_id_cache.pop(cache_key, None)

    try:
        raw_val = await get_redis().get(cache_key)
        if raw_val is not None:
            mid = None if raw_val == "null" else int(raw_val)
            _dtdd_media_id_cache[cache_key] = (now + _DTDD_CACHE_TTL_SECONDS, mid)
            return True, mid
    except Exception:
        pass
    return False, None


async def _set_cached_dtdd_media_id(imdb_id: str, media_id: int | None) -> None:
    cache_key = f"trackit:dtdd:media_id:{imdb_id}"
    _dtdd_media_id_cache[cache_key] = (time.monotonic() + _DTDD_CACHE_TTL_SECONDS, media_id)
    _dtdd_media_id_cache.move_to_end(cache_key)
    while len(_dtdd_media_id_cache) > _DTDD_LOCAL_CACHE_MAX:
        _dtdd_media_id_cache.popitem(last=False)

    try:
        await get_redis().set(
            cache_key,
            "null" if media_id is None else str(media_id),
            ex=_DTDD_CACHE_TTL_SECONDS,
        )
    except Exception:
        pass


async def _get_cached_dtdd_stats(
    imdb_id: str, season: int | None, episode: int | None
) -> list[dict[str, Any]] | None:
    cache_key = _dtdd_stats_cache_key(imdb_id, season, episode)
    now = time.monotonic()
    local = _dtdd_local_cache.get(cache_key)
    if local is not None:
        exp, data = local
        if now < exp:
            _dtdd_local_cache.move_to_end(cache_key)
            return data
        _dtdd_local_cache.pop(cache_key, None)

    try:
        raw_json = await get_redis().get(cache_key)
        if raw_json:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                _dtdd_local_cache[cache_key] = (now + _DTDD_CACHE_TTL_SECONDS, parsed)
                return parsed
    except Exception:
        pass
    return None


async def _set_cached_dtdd_stats(
    imdb_id: str, season: int | None, episode: int | None, stats: list[dict[str, Any]]
) -> None:
    cache_key = _dtdd_stats_cache_key(imdb_id, season, episode)
    _dtdd_local_cache[cache_key] = (time.monotonic() + _DTDD_CACHE_TTL_SECONDS, stats)
    _dtdd_local_cache.move_to_end(cache_key)
    while len(_dtdd_local_cache) > _DTDD_LOCAL_CACHE_MAX:
        _dtdd_local_cache.popitem(last=False)

    try:
        await get_redis().set(cache_key, json.dumps(stats), ex=_DTDD_CACHE_TTL_SECONDS)
    except Exception:
        pass


async def fetch_dtdd_warnings(
    imdb_id: str | None,
    *,
    season: int | None = None,
    episode: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[list[SuitabilityWarningOut], bool]:
    """Fetch content warnings from DoesTheDogDie API by IMDb ID (title or episode).

    Only called on explicit user reveal actions and cached for 24h to preserve DTDD quota.
    """
    settings = get_settings()
    api_key = (settings.dtdd_api_key or "").strip()
    clean_imdb = (imdb_id or "").strip()
    if not api_key or not clean_imdb:
        return [], False

    stats = await _get_cached_dtdd_stats(clean_imdb, season, episode)
    if stats is None:
        headers = {"X-API-KEY": api_key, "Accept": "application/json"}
        base_url = settings.dtdd_base_url.rstrip("/")
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(base_url=base_url, timeout=6.0)
        try:
            hit, media_id = await _get_cached_dtdd_media_id(clean_imdb)
            if not hit:
                search_resp = await client.get(
                    "/dddsearch", params={"imdb": clean_imdb}, headers=headers
                )
                if search_resp.status_code != 200:
                    return [], False
                items = (search_resp.json() or {}).get("items") or []
                matched = next(
                    (
                        it
                        for it in items
                        if isinstance(it, dict)
                        and it.get("id") is not None
                        and str(it.get("imdbId") or "").strip().lower() == clean_imdb.lower()
                    ),
                    items[0] if items and isinstance(items[0], dict) else None,
                )
                media_id = (
                    int(matched["id"])
                    if matched and matched.get("id") is not None
                    else None
                )
                await _set_cached_dtdd_media_id(clean_imdb, media_id)

            if media_id is None:
                await _set_cached_dtdd_stats(clean_imdb, season, episode, [])
                return [], True

            params: dict[str, Any] = {}
            if season is not None and episode is not None:
                params["index1"] = season
                params["index2"] = episode
            media_resp = await client.get(f"/media/{media_id}", params=params, headers=headers)
            if media_resp.status_code != 200:
                return [], False
            raw_stats = (media_resp.json() or {}).get("topicItemStats") or []
            stats = [s for s in raw_stats if isinstance(s, dict)]
            await _set_cached_dtdd_stats(clean_imdb, season, episode, stats)
        except Exception as exc:
            logger.debug("DoesTheDogDie lookup skipped for %s: %s", clean_imdb, exc)
            return [], False
        finally:
            if owns_client:
                await client.aclose()

    by_category: dict[str, SuitabilityWarningOut] = {}
    for entry in stats:
        yes_sum = int(entry.get("yesSum") or 0)
        no_sum = int(entry.get("noSum") or 0)
        if yes_sum <= no_sum or yes_sum < 2:
            continue
        topic_name = str((entry.get("topic") or {}).get("name") or "").strip().lower()
        if not topic_name:
            continue

        for category, label, severity, needles in _DTDD_TOPIC_RULES:
            if any(needle in topic_name for needle in needles):
                existing = by_category.get(category)
                if existing is None or yes_sum > existing.yes_votes:
                    by_category[category] = SuitabilityWarningOut(
                        category=category,
                        label=label,
                        severity=severity,
                        source="dtdd",
                        yes_votes=yes_sum,
                        no_votes=no_sum,
                    )
                break

    return list(by_category.values()), True


def build_content_suitability(
    media_type: str,
    tmdb_raw: dict[str, Any],
    *,
    region: str = "US",
    dtdd_warnings: list[SuitabilityWarningOut] | None = None,
    dtdd_used: bool = False,
) -> ContentSuitabilityOut:
    certification, cert_country = extract_tmdb_certification(
        media_type, tmdb_raw, region=region
    )
    tmdb_warnings = extract_tmdb_keyword_warnings(media_type, tmdb_raw)

    merged: dict[str, SuitabilityWarningOut] = {}
    for w in tmdb_warnings:
        merged[w.category] = w
    for w in dtdd_warnings or []:
        prev = merged.get(w.category)
        if prev is None or w.source == "dtdd":
            merged[w.category] = w

    warnings = sorted(
        merged.values(),
        key=lambda w: (-_SEVERITY_RANK.get(w.severity, 0), -w.yes_votes, w.label),
    )

    sources: list[str] = []
    if certification or tmdb_warnings or tmdb_raw:
        sources.append("tmdb")
    if dtdd_used:
        sources.append("dtdd")

    cert_upper = (certification or "").strip().upper()
    has_severe = any(w.severity == "severe" for w in warnings)
    has_moderate = any(w.severity == "moderate" for w in warnings)
    has_any_warning = len(warnings) > 0

    if (
        cert_upper in _ADULT_CERTS
        or has_severe
        or (cert_upper in _RESTRICTED_CERTS and has_moderate)
    ):
        verdict = "unsafe"
        verdict_label = "Avoid with Family / Parents"
        safe_with_parents: bool | None = False
    elif cert_upper in _RESTRICTED_CERTS or cert_upper in _CAUTION_CERTS or has_any_warning:
        verdict = "caution"
        verdict_label = "Use Caution"
        safe_with_parents = False if cert_upper in _RESTRICTED_CERTS else None
    elif cert_upper in _SAFE_CERTS or dtdd_used:
        verdict = "safe"
        verdict_label = "Parent-Safe"
        safe_with_parents = True
    else:
        verdict = "unknown"
        verdict_label = "Not Rated Yet"
        safe_with_parents = None

    return ContentSuitabilityOut(
        verdict=verdict,
        verdict_label=verdict_label,
        certification=certification,
        certification_country=cert_country,
        safe_with_parents=safe_with_parents,
        warnings=warnings,
        sources=sources,
    )

