from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.schemas import GenreOut
from app.services.tmdb_client import TMDBClient, TMDBError, TMDBNotConfiguredError

_CACHE_TTL_SECONDS = 6 * 3600

_DEFAULT_MOVIE_GENRES: list[tuple[int, str]] = [
    (28, "Action"),
    (12, "Adventure"),
    (16, "Animation"),
    (35, "Comedy"),
    (80, "Crime"),
    (99, "Documentary"),
    (18, "Drama"),
    (10751, "Family"),
    (14, "Fantasy"),
    (36, "History"),
    (27, "Horror"),
    (10402, "Music"),
    (9648, "Mystery"),
    (10749, "Romance"),
    (878, "Science Fiction"),
    (53, "Thriller"),
    (10752, "War"),
    (37, "Western"),
]

_DEFAULT_TV_GENRES: list[tuple[int, str]] = [
    (10759, "Action & Adventure"),
    (16, "Animation"),
    (35, "Comedy"),
    (80, "Crime"),
    (99, "Documentary"),
    (18, "Drama"),
    (10751, "Family"),
    (10762, "Kids"),
    (9648, "Mystery"),
    (10763, "News"),
    (10764, "Reality"),
    (10765, "Sci-Fi & Fantasy"),
    (10766, "Soap"),
    (10767, "Talk"),
    (10768, "War & Politics"),
    (37, "Western"),
]

# Phrase / token -> (origin_country, original_language | None)
_COUNTRY_LANGUAGE_ALIASES: dict[str, tuple[str | None, str | None]] = {
    "south korea": ("KR", "ko"),
    "india": ("IN", None),
    "indian": ("IN", None),
    "bollywood": ("IN", "hi"),
    "hindi": ("IN", "hi"),
    "tamil": ("IN", "ta"),
    "kollywood": ("IN", "ta"),
    "telugu": ("IN", "te"),
    "tollywood": ("IN", "te"),
    "malayalam": ("IN", "ml"),
    "kannada": ("IN", "kn"),
    "marathi": ("IN", "mr"),
    "punjabi": ("IN", "pa"),
    "bengali": ("IN", "bn"),
    "usa": ("US", None),
    "american": ("US", None),
    "hollywood": ("US", None),
    "uk": ("GB", None),
    "british": ("GB", None),
    "britain": ("GB", None),
    "england": ("GB", None),
    "korea": ("KR", None),
    "korean": ("KR", "ko"),
    "kdrama": ("KR", "ko"),
    "k-drama": ("KR", "ko"),
    "japan": ("JP", None),
    "japanese": ("JP", "ja"),
    "anime": ("JP", "ja"),
    "france": ("FR", "fr"),
    "french": ("FR", "fr"),
    "spain": ("ES", "es"),
    "spanish": ("ES", "es"),
    "germany": ("DE", "de"),
    "german": ("DE", "de"),
    "italy": ("IT", "it"),
    "italian": ("IT", "it"),
    "china": ("CN", "zh"),
    "chinese": ("CN", "zh"),
    "canada": ("CA", None),
    "canadian": ("CA", None),
    "australia": ("AU", None),
    "australian": ("AU", None),
    "turkey": ("TR", "tr"),
    "turkish": ("TR", "tr"),
    "mexico": ("MX", "es"),
    "mexican": ("MX", "es"),
    "brazil": ("BR", "pt"),
    "brazilian": ("BR", "pt"),
    "pakistan": ("PK", "ur"),
    "pakistani": ("PK", "ur"),
}

# Genre aliases -> normalized concept key -> (movie_genre_ids, tv_genre_ids, tv_fallback_keywords)
_GENRE_CONCEPTS: dict[str, tuple[list[int], list[int], list[str]]] = {
    "action": ([28], [10759], []),
    "adventure": ([12], [10759], []),
    "action & adventure": ([28, 12], [10759], []),
    "animation": ([16], [16], []),
    "animated": ([16], [16], []),
    "anime": ([16], [16], ["anime"]),
    "comedy": ([35], [35], []),
    "comedies": ([35], [35], []),
    "funny": ([35], [35], []),
    "crime": ([80], [80], []),
    "documentary": ([99], [99], []),
    "documentaries": ([99], [99], []),
    "docuseries": ([99], [99], []),
    "drama": ([18], [18], []),
    "dramas": ([18], [18], []),
    "family": ([10751], [10751], []),
    "kids": ([10751], [10762, 10751], []),
    "children": ([10751], [10762, 10751], []),
    "fantasy": ([14], [10765], []),
    "history": ([36], [], ["history", "historical"]),
    "historical": ([36], [], ["historical", "history"]),
    "horror": ([27], [], ["horror"]),
    "scary": ([27], [], ["horror"]),
    "music": ([10402], [], ["music"]),
    "musical": ([10402], [], ["musical"]),
    "mystery": ([9648], [9648], []),
    "romance": ([10749], [], ["romance"]),
    "romantic": ([10749], [], ["romance"]),
    "romcom": ([10749, 35], [35], ["romance"]),
    "rom-com": ([10749, 35], [35], ["romance"]),
    "romantic comedy": ([10749, 35], [35], ["romance"]),
    "science fiction": ([878], [10765], []),
    "sci-fi": ([878], [10765], []),
    "scifi": ([878], [10765], []),
    "sci fi": ([878], [10765], []),
    "sci-fi & fantasy": ([878, 14], [10765], []),
    "thriller": ([53], [9648], ["thriller"]),
    "thrillers": ([53], [9648], ["thriller"]),
    "suspense": ([53], [9648], ["suspense"]),
    "war": ([10752], [10768], []),
    "war & politics": ([10752], [10768], []),
    "politics": ([], [10768], ["politics"]),
    "western": ([37], [37], []),
    "reality": ([], [10764], ["reality"]),
    "sitcom": ([35], [35], ["sitcom"]),
}

# Theme phrases -> expanded TMDB /search/keyword query candidates + optional fallback genres
_THEME_EXPANSIONS: dict[str, tuple[list[str], list[int], list[int]]] = {
    "independence day": (
        ["independence day", "independence", "patriotism", "patriotic", "freedom fighter", "army"],
        [36, 10752],
        [10768, 18],
    ),
    "patriotic": (
        ["patriotism", "patriotic", "independence", "army", "military"],
        [36, 10752],
        [10768],
    ),
    "patriotism": (
        ["patriotism", "patriotic", "independence", "army"],
        [36, 10752],
        [10768],
    ),
    "republic day": (
        ["independence", "patriotism", "army", "india"],
        [36, 10752],
        [10768],
    ),
    "holiday": (["holiday", "christmas", "thanksgiving"], [10751, 35], [10751, 35]),
    "holidays": (["holiday", "christmas", "thanksgiving"], [10751, 35], [10751, 35]),
    "festive": (["holiday", "christmas", "festival"], [10751, 35], [10751, 35]),
    "christmas": (["christmas", "holiday", "santa claus"], [10751, 35], [10751, 35]),
    "xmas": (["christmas", "holiday"], [10751, 35], [10751, 35]),
    "halloween": (["halloween", "haunted house"], [27, 10751], [9648]),
    "valentine": (["valentine's day", "romance"], [10749], []),
    "valentines": (["valentine's day", "romance"], [10749], []),
    "new year": (["new year", "new year's eve"], [10749, 35], []),
    "diwali": (["diwali", "festival"], [18, 10751], []),
    "superhero": (["superhero"], [28, 878], [10759, 10765]),
    "superheroes": (["superhero"], [28, 878], [10759, 10765]),
    "time travel": (["time travel"], [878], [10765]),
    "zombie": (["zombie"], [27], []),
    "zombies": (["zombie"], [27], []),
    "heist": (["heist"], [80, 53], [80]),
    "true crime": (["true crime"], [99, 80], [99, 80]),
    "true story": (["based on true story"], [18, 36], [18, 99]),
    "biopic": (["biography", "based on true story"], [18, 36], [18]),
    "biography": (["biography"], [18, 36], [18]),
    "post apocalyptic": (["post-apocalyptic future", "apocalypse"], [878, 28], [10765]),
    "space": (["space", "outer space"], [878], [10765]),
}

_PLURAL_MOVIE_WORDS = {"movies", "films"}
_PLURAL_TV_WORDS = {"shows", "series", "kdrama", "k-drama", "sitcom", "sitcoms", "docuseries"}
_SINGULAR_MOVIE_WORDS = {"movie", "film", "cinema"}
_SINGULAR_TV_WORDS = {"show", "tv"}
_STOPWORDS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "in",
    "of",
    "on",
    "for",
    "from",
    "with",
    "about",
    "related",
    "to",
    "best",
    "top",
    "good",
    "great",
    "popular",
    "trending",
    "new",
    "old",
    "watch",
    "all",
    "tv",
    "show",
    "shows",
    "series",
    "movie",
    "movies",
    "film",
    "films",
    "cinema",
}

_genre_cache: dict[tuple[str, str], tuple[float, list[GenreOut]]] = {}
_keyword_cache: dict[tuple[str, str, str], tuple[float, list[int]]] = {}


@dataclass
class SmartSearchIntent:
    is_category_query: bool = False
    explicit_media: str | None = None  # "movie" | "tv" | None
    upcoming: bool = False
    movie_genre_ids: list[int] = field(default_factory=list)
    tv_genre_ids: list[int] = field(default_factory=list)
    origin_country: str | None = None
    original_language: str | None = None
    keyword_queries: list[str] = field(default_factory=list)
    tv_extra_keywords: list[str] = field(default_factory=list)
    fallback_movie_genres: list[int] = field(default_factory=list)
    fallback_tv_genres: list[int] = field(default_factory=list)
    fallback_search_query: str = ""


def _normalize_text(value: str) -> str:
    cleaned = re.sub(r"[^\w\s&-]", " ", value.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _dedupe_ints(values: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _dedupe_strs(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        key = v.strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(v.strip())
    return out


async def get_genre_catalog(
    tmdb: TMDBClient,
) -> tuple[list[GenreOut], list[GenreOut]]:
    """Return movie & TV genres via TMDB API (TTL-cached with static fallback)."""
    cache_ns = f"{tmdb.base_url}:{tmdb.api_key or ''}"
    now = time.monotonic()

    async def _load(media: str, fallback: list[tuple[int, str]]) -> list[GenreOut]:
        key = (cache_ns, media)
        cached = _genre_cache.get(key)
        if cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        if tmdb.is_configured:
            try:
                raw = await tmdb.get_genres(media)
                rows = raw.get("genres") or []
                parsed = [
                    GenreOut(id=int(g["id"]), name=str(g["name"]))
                    for g in rows
                    if isinstance(g, dict) and g.get("id") is not None and g.get("name")
                ]
                if parsed:
                    _genre_cache[key] = (now, parsed)
                    return parsed
            except (TMDBNotConfiguredError, TMDBError):
                pass
        return [GenreOut(id=gid, name=gname) for gid, gname in fallback]

    movie_genres, tv_genres = await asyncio.gather(
        _load("movie", _DEFAULT_MOVIE_GENRES),
        _load("tv", _DEFAULT_TV_GENRES),
    )
    return movie_genres, tv_genres


async def resolve_keyword_ids(
    tmdb: TMDBClient,
    phrases: list[str],
    *,
    max_ids: int = 6,
) -> list[int]:
    """Resolve one or more keyword phrases to TMDB keyword IDs via /search/keyword."""
    if not tmdb.is_configured or not phrases:
        return []
    cache_ns = f"{tmdb.base_url}:{tmdb.api_key or ''}"
    now = time.monotonic()
    norms = [p.lower().strip() for p in _dedupe_strs(phrases) if p.strip()]
    if not norms:
        return []

    async def _fetch_phrase(norm: str) -> list[int]:
        ckey = (cache_ns, "kw", norm)
        cached = _keyword_cache.get(ckey)
        if cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        try:
            data = await tmdb.search_keywords(norm, page=1)
            rows = data.get("results") or []
            exact = [
                int(r["id"])
                for r in rows
                if isinstance(r, dict)
                and r.get("id") is not None
                and str(r.get("name") or "").strip().lower() == norm
            ]
            others = [
                int(r["id"])
                for r in rows
                if isinstance(r, dict)
                and r.get("id") is not None
                and int(r["id"]) not in exact
            ]
            ids = (exact + others)[:3]
            _keyword_cache[ckey] = (now, ids)
            return ids
        except (TMDBNotConfiguredError, TMDBError):
            return []

    results = await asyncio.gather(*(_fetch_phrase(n) for n in norms))
    collected: list[int] = []
    for ids in results:
        for kid in ids:
            if kid not in collected:
                collected.append(kid)
            if len(collected) >= max_ids:
                return collected
    return collected


def resolve_genre_for_media(
    genre_input: str,
    media_type: str,
    movie_genres: list[GenreOut],
    tv_genres: list[GenreOut],
) -> tuple[list[int], list[str]]:
    """Resolve a genre name or numeric ID for 'movie' or 'tv'."""
    cleaned = _normalize_text(genre_input)
    if not cleaned:
        return [], []

    # Numeric ID passed directly: map across movie/tv concepts if needed
    if cleaned.isdigit():
        gid = int(cleaned)
        if media_type == "movie":
            if any(g.id == gid for g in movie_genres):
                return [gid], []
            match_tv = next((g.name for g in tv_genres if g.id == gid), None)
            if match_tv:
                cleaned = _normalize_text(match_tv)
        else:
            if any(g.id == gid for g in tv_genres):
                return [gid], []
            match_movie = next((g.name for g in movie_genres if g.id == gid), None)
            if match_movie:
                cleaned = _normalize_text(match_movie)

    concept = _GENRE_CONCEPTS.get(cleaned)
    if concept:
        m_ids, tv_ids, tv_kws = concept
        if media_type == "movie":
            return list(m_ids), []
        return list(tv_ids), list(tv_kws)

    target_list = movie_genres if media_type == "movie" else tv_genres
    for g in target_list:
        if _normalize_text(g.name) == cleaned:
            return [g.id], []
    for g in target_list:
        if cleaned in _normalize_text(g.name):
            return [g.id], []
    return [], []


def parse_smart_search_query(
    query: str,
    movie_genres: list[GenreOut],
    tv_genres: list[GenreOut],
) -> SmartSearchIntent:
    """Detect whether a search query expresses a category/theme/country browse intent."""
    norm = _normalize_text(query)
    if not norm:
        return SmartSearchIntent()

    words = norm.split()
    has_plural_movie = any(w in _PLURAL_MOVIE_WORDS for w in words)
    has_plural_tv = any(w in _PLURAL_TV_WORDS for w in words)
    has_singular_media = any(w in _SINGULAR_MOVIE_WORDS or w in _SINGULAR_TV_WORDS for w in words)

    explicit_media: str | None = None
    if has_plural_movie and not has_plural_tv:
        explicit_media = "movie"
    elif has_plural_tv and not has_plural_movie:
        explicit_media = "tv"
    elif has_singular_media:
        has_m = any(w in _SINGULAR_MOVIE_WORDS for w in words)
        has_t = any(w in _SINGULAR_TV_WORDS for w in words)
        if has_m and not has_t:
            explicit_media = "movie"
        elif has_t and not has_m:
            explicit_media = "tv"

    matched_spans: list[str] = []
    origin_country: str | None = None
    original_language: str | None = None
    movie_gids: list[int] = []
    tv_gids: list[int] = []
    tv_extra_kws: list[str] = []
    kw_queries: list[str] = []
    fallback_m_gids: list[int] = []
    fallback_tv_gids: list[int] = []
    matched_theme = False
    matched_genre = False
    matched_country = False

    # Build genre lookup from live/default TMDB genres too
    dynamic_genre_names = {
        _normalize_text(g.name) for g in movie_genres + tv_genres
    }

    # Greedy multi-word matching (3 -> 2 -> 1 words) on normalized text
    remaining_tokens = list(words)

    def _consume_phrase(phrase: str) -> bool:
        p_tokens = phrase.split()
        n = len(p_tokens)
        for i in range(len(remaining_tokens) - n + 1):
            if remaining_tokens[i : i + n] == p_tokens:
                del remaining_tokens[i : i + n]
                return True
        return False

    # 1. Check multi-word genres & countries & themes first (longest first)
    all_multi_phrases = sorted(
        {
            p
            for p in (
                list(_COUNTRY_LANGUAGE_ALIASES.keys())
                + list(_GENRE_CONCEPTS.keys())
                + list(_THEME_EXPANSIONS.keys())
                + list(dynamic_genre_names)
            )
            if " " in p
        },
        key=lambda x: len(x.split()),
        reverse=True,
    )

    for phrase in all_multi_phrases:
        # Guard: standalone literal title (e.g. "independence day") stays title search
        if phrase in _THEME_EXPANSIONS and norm == phrase:
            continue
        if _consume_phrase(phrase):
            matched_spans.append(phrase)
            if phrase in _COUNTRY_LANGUAGE_ALIASES:
                c, lang = _COUNTRY_LANGUAGE_ALIASES[phrase]
                origin_country = origin_country or c
                original_language = original_language or lang
                matched_country = True
            if phrase in _GENRE_CONCEPTS or phrase in dynamic_genre_names:
                m_ids, _ = resolve_genre_for_media(phrase, "movie", movie_genres, tv_genres)
                t_ids, t_kws = resolve_genre_for_media(phrase, "tv", movie_genres, tv_genres)
                movie_gids.extend(m_ids)
                tv_gids.extend(t_ids)
                tv_extra_kws.extend(t_kws)
                matched_genre = True
            if phrase in _THEME_EXPANSIONS:
                kws, fmg, ftg = _THEME_EXPANSIONS[phrase]
                kw_queries.extend(kws)
                fallback_m_gids.extend(fmg)
                fallback_tv_gids.extend(ftg)
                matched_theme = True

    # 2. Check single-word matches in remaining tokens
    matched_upcoming = False
    if _consume_phrase("coming soon"):
        matched_upcoming = True

    leftover_content: list[str] = []
    for tok in remaining_tokens:
        if tok == "upcoming":
            matched_upcoming = True
            continue
        if tok in _COUNTRY_LANGUAGE_ALIASES:
            c, lang = _COUNTRY_LANGUAGE_ALIASES[tok]
            origin_country = origin_country or c
            original_language = original_language or lang
            matched_country = True
            if tok in _GENRE_CONCEPTS:
                m_ids, _ = resolve_genre_for_media(tok, "movie", movie_genres, tv_genres)
                t_ids, t_kws = resolve_genre_for_media(tok, "tv", movie_genres, tv_genres)
                movie_gids.extend(m_ids)
                tv_gids.extend(t_ids)
                tv_extra_kws.extend(t_kws)
                matched_genre = True
            continue
        if (tok in _GENRE_CONCEPTS or tok in dynamic_genre_names) and (
            tok != "scary" or has_plural_movie or has_plural_tv
        ):
            m_ids, _ = resolve_genre_for_media(tok, "movie", movie_genres, tv_genres)
            t_ids, t_kws = resolve_genre_for_media(tok, "tv", movie_genres, tv_genres)
            movie_gids.extend(m_ids)
            tv_gids.extend(t_ids)
            tv_extra_kws.extend(t_kws)
            matched_genre = True
            continue
        if tok in _THEME_EXPANSIONS:
            # Bare single-word theme like "holiday" without plural media word or country:
            # only treat as theme if plural ("holidays") OR paired with another qualifier
            if len(words) > 1 or tok in {"holidays", "superheroes", "zombies", "biopic"}:
                kws, fmg, ftg = _THEME_EXPANSIONS[tok]
                kw_queries.extend(kws)
                fallback_m_gids.extend(fmg)
                fallback_tv_gids.extend(ftg)
                matched_theme = True
                continue
        if tok in _STOPWORDS:
            continue
        leftover_content.append(tok)

    # Guard against literal title false positives (e.g. "Scary Movie", "American Pie")
    has_strong_media_word = has_plural_movie or has_plural_tv
    is_category = False
    if matched_theme or matched_upcoming:
        is_category = True
    elif matched_genre and (has_strong_media_word or has_singular_media or not leftover_content):
        is_category = True
    elif matched_country and (
        has_strong_media_word or has_singular_media or not leftover_content or matched_genre
    ):
        is_category = True
    elif has_strong_media_word and leftover_content:
        # e.g. "vampire movies", "heist series", "detective shows"
        is_category = True

    # Don't let singular "movie"/"show" + unrecognized leftover word trigger category search
    if matched_genre and not matched_country and not matched_theme and not has_strong_media_word:
        if leftover_content:
            is_category = False

    if not is_category:
        return SmartSearchIntent(is_category_query=False)

    # Remaining descriptive tokens (e.g. "vampire" in "vampire movies") hit keyword search
    if leftover_content:
        if len(leftover_content) > 1:
            kw_queries.append(" ".join(leftover_content))
        kw_queries.extend(leftover_content)

    all_media_words = (
        _PLURAL_MOVIE_WORDS
        | _PLURAL_TV_WORDS
        | _SINGULAR_MOVIE_WORDS
        | _SINGULAR_TV_WORDS
    )
    return SmartSearchIntent(
        is_category_query=True,
        explicit_media=explicit_media,
        upcoming=matched_upcoming,
        movie_genre_ids=_dedupe_ints(movie_gids),
        tv_genre_ids=_dedupe_ints(tv_gids),
        origin_country=origin_country,
        original_language=original_language,
        keyword_queries=_dedupe_strs(kw_queries),
        tv_extra_keywords=_dedupe_strs(tv_extra_kws),
        fallback_movie_genres=_dedupe_ints(fallback_m_gids),
        fallback_tv_genres=_dedupe_ints(fallback_tv_gids),
        fallback_search_query=" ".join(
            [w for w in words if w not in all_media_words]
        ).strip()
        or norm,
    )


_PARENT_SAFE_MOVIE_CERTS = {
    "US": "PG-13",
    "CA": "PG",
    "GB": "12A",
    "AU": "PG",
    "DE": "12",
    "FR": "12",
    "IN": "UA",
}
_PARENT_SAFE_TV_CERTS = {
    "US": "TV-PG",
    "CA": "PG",
    "GB": "12",
    "AU": "PG",
    "DE": "12",
    "FR": "12",
    "IN": "U/A 13+",
}


def build_discover_params(
    media_type: str,
    *,
    genre_ids: list[int] | None = None,
    keyword_ids: list[int] | None = None,
    origin_country: str | None = None,
    original_language: str | None = None,
    sort: str | None = None,
    upcoming: bool = False,
    parent_safe: bool = False,
    cert_country: str = "US",
    watch_provider_ids: list[int] | None = None,
    watch_region: str | None = None,
    page: int = 1,
) -> dict[str, Any]:
    """Build TMDB /discover/{media_type} query parameters."""
    params: dict[str, Any] = {
        "include_adult": "false",
        "page": page,
    }
    if watch_provider_ids:
        params["with_watch_providers"] = "|".join(str(pid) for pid in watch_provider_ids)
        params["watch_region"] = (watch_region or "US").strip().upper() or "US"
    if parent_safe:
        cc = (cert_country or "US").strip().upper() or "US"
        params["certification_country"] = cc
        if media_type == "movie":
            params["certification.lte"] = _PARENT_SAFE_MOVIE_CERTS.get(cc, "PG-13")
        else:
            params["certification.lte"] = _PARENT_SAFE_TV_CERTS.get(cc, "TV-PG")
    if upcoming:
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        horizon = (date.today() + timedelta(days=365)).isoformat()
        date_field = "primary_release_date" if media_type == "movie" else "first_air_date"
        params[f"{date_field}.gte"] = tomorrow
        params[f"{date_field}.lte"] = horizon

    if sort == "top_rated":
        params["sort_by"] = "vote_average.desc"
        params["vote_count.gte"] = 50
    elif sort == "newest":
        params["sort_by"] = (
            "primary_release_date.desc" if media_type == "movie" else "first_air_date.desc"
        )
        params["vote_count.gte"] = 5
    elif sort == "soonest":
        params["sort_by"] = (
            "primary_release_date.asc" if media_type == "movie" else "first_air_date.asc"
        )
    else:
        params["sort_by"] = "popularity.desc"

    if genre_ids:
        params["with_genres"] = ",".join(str(g) for g in genre_ids)
    if keyword_ids:
        params["with_keywords"] = "|".join(str(k) for k in keyword_ids)
    if origin_country:
        params["with_origin_country"] = origin_country.upper()
    if original_language:
        params["with_original_language"] = original_language.lower()
    return params
