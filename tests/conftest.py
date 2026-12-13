from collections.abc import AsyncGenerator
from typing import Any

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.compat.routers import scrobble as scrobble_router
from app.database import get_db
from app.deps import get_session_factory, get_tmdb_client
from app.main import app
from app.models import Base
from app.services.tmdb_client import TMDBClient, TMDBError


class MockTMDBClient(TMDBClient):
    def __init__(self) -> None:
        super().__init__(api_key="mock-tmdb-key", base_url="https://mock.tmdb")

    @property
    def is_configured(self) -> bool:
        return True

    async def search_multi(self, query: str, page: int = 1) -> dict[str, Any]:
        return {
            "total_results": 2,
            "results": [
                {
                    "id": 1399,
                    "media_type": "tv",
                    "name": "Game of Thrones",
                    "first_air_date": "2011-04-17",
                    "overview": "Seven noble families fight for control of Westeros.",
                    "poster_path": "/got.jpg",
                },
                {
                    "id": 278,
                    "media_type": "movie",
                    "title": "The Shawshank Redemption",
                    "release_date": "1994-09-23",
                    "overview": "Framed in the 1940s...",
                    "poster_path": "/shawshank.jpg",
                },
            ],
        }

    async def search_movies(self, query: str, page: int = 1) -> dict[str, Any]:
        return {
            "total_results": 1,
            "results": [
                {
                    "id": 278,
                    "title": "The Shawshank Redemption",
                    "release_date": "1994-09-23",
                    "popularity": 99.5,
                }
            ],
        }

    async def search_shows(self, query: str, page: int = 1) -> dict[str, Any]:
        return {
            "total_results": 1,
            "results": [
                {
                    "id": 1399,
                    "name": "Game of Thrones",
                    "first_air_date": "2011-04-17",
                    "popularity": 120.0,
                }
            ],
        }

    async def get_movie(self, tmdb_id: int) -> dict[str, Any]:
        if tmdb_id == 278:
            return {
                "id": 278,
                "title": "The Shawshank Redemption",
                "overview": "Two imprisoned men bond over a number of years.",
                "poster_path": "/shawshank.jpg",
                "backdrop_path": "/shawshank_bg.jpg",
                "runtime": 142,
                "release_date": "1994-09-23",
                "external_ids": {"imdb_id": "tt0111161", "tvdb_id": None},
            }
        if tmdb_id == 766:
            return {
                "id": 766,
                "title": "Evil Dead II",
                "overview": "Ash Williams returns to the cabin.",
                "poster_path": "/evildead2.jpg",
                "backdrop_path": "",
                "runtime": 84,
                "release_date": "1987-03-13",
                "external_ids": {"imdb_id": "tt0092991", "tvdb_id": 3552},
            }
        raise TMDBError("Not found")

    async def get_show(self, tmdb_id: int) -> dict[str, Any]:
        if tmdb_id == 1399:
            return {
                "id": 1399,
                "name": "Game of Thrones",
                "overview": "Seven noble families...",
                "poster_path": "/got.jpg",
                "backdrop_path": "/got_bg.jpg",
                "status": "Ended",
                "number_of_episodes": 3,
                "episode_run_time": [55],
                "first_air_date": "2011-04-17",
                "external_ids": {"imdb_id": "tt0944947", "tvdb_id": 121361},
                "seasons": [
                    {"season_number": 0},
                    {"season_number": 1},
                ],
            }
        if tmdb_id == 1400:
            return {
                "id": 1400,
                "name": "CatchUp Series",
                "overview": "Multi-season series for catch-up test.",
                "poster_path": "/catchup.jpg",
                "backdrop_path": "",
                "status": "Returning Series",
                "number_of_episodes": 4,
                "episode_run_time": [45],
                "first_air_date": "2020-01-01",
                "external_ids": {"imdb_id": None, "tvdb_id": None},
                "seasons": [
                    {"season_number": 1},
                    {"season_number": 2},
                ],
            }
        raise TMDBError("Not found")

    async def get_season(self, tmdb_id: int, season_number: int) -> dict[str, Any]:
        if tmdb_id == 1399 and season_number == 0:
            return {
                "season_number": 0,
                "name": "Specials",
                "air_date": "2010-12-05",
                "episodes": [
                    {
                        "id": 999001,
                        "episode_number": 1,
                        "name": "Inside Game of Thrones",
                        "air_date": "2010-12-05",
                        "runtime": 30,
                    }
                ],
            }
        if tmdb_id == 1399 and season_number == 1:
            return {
                "season_number": 1,
                "name": "Season 1",
                "air_date": "2011-04-17",
                "episodes": [
                    {
                        "id": 63056,
                        "episode_number": 1,
                        "name": "Winter Is Coming",
                        "air_date": "2011-04-17",
                        "runtime": 62,
                        "external_ids": {"imdb_id": "tt1480055", "tvdb_id": 3254641},
                    },
                    {
                        "id": 63057,
                        "episode_number": 2,
                        "name": "The Kingsroad",
                        "air_date": "2011-04-24",
                        "runtime": 56,
                        "external_ids": {"imdb_id": "tt1668746", "tvdb_id": 3436411},
                    },
                    {
                        "id": 63058,
                        "episode_number": 3,
                        "name": "Unaired Future Episode",
                        "air_date": "2099-01-01",
                        "runtime": 55,
                    },
                ],
            }
        if tmdb_id == 1400 and season_number == 1:
            return {
                "season_number": 1,
                "name": "Season 1",
                "air_date": "2020-01-01",
                "episodes": [
                    {
                        "id": 70001,
                        "episode_number": 1,
                        "name": "Pilot",
                        "air_date": "2020-01-01",
                        "runtime": 45,
                    },
                    {
                        "id": 70002,
                        "episode_number": 2,
                        "name": "Second",
                        "air_date": "2020-01-08",
                        "runtime": 45,
                    },
                ],
            }
        if tmdb_id == 1400 and season_number == 2:
            return {
                "season_number": 2,
                "name": "Season 2",
                "air_date": "2021-01-01",
                "episodes": [
                    {
                        "id": 70003,
                        "episode_number": 1,
                        "name": "S2 Start",
                        "air_date": "2021-01-01",
                        "runtime": 45,
                    },
                    {
                        "id": 70004,
                        "episode_number": 2,
                        "name": "S2 Next",
                        "air_date": "2021-01-08",
                        "runtime": 45,
                    },
                ],
            }
        raise TMDBError("Not found")

    async def find_by_external_id(
        self, external_id: str | int, external_source: str
    ) -> dict[str, Any]:
        if external_id == "tt0111161" and external_source == "imdb_id":
            return {"movie_results": [{"id": 278}], "tv_results": [], "tv_episode_results": []}
        if external_id == "tt0092991" and external_source == "imdb_id":
            return {"movie_results": [{"id": 766}], "tv_results": [], "tv_episode_results": []}
        if external_id == "tt0944947" and external_source == "imdb_id":
            return {"movie_results": [], "tv_results": [{"id": 1399}], "tv_episode_results": []}
        if str(external_id) == "121361" and external_source == "tvdb_id":
            return {"movie_results": [], "tv_results": [{"id": 1399}], "tv_episode_results": []}
        if str(external_id) == "3254641" and external_source == "tvdb_id":
            return {
                "movie_results": [],
                "tv_results": [],
                "tv_episode_results": [
                    {"show_id": 1399, "season_number": 1, "episode_number": 1}
                ],
            }
        return {"movie_results": [], "tv_results": [], "tv_episode_results": []}

    async def trending(
        self, media_type: str, time_window: str = "week", page: int = 1
    ) -> dict[str, Any]:
        if media_type == "movie":
            return {
                "results": [
                    {
                        "id": 278,
                        "title": "The Shawshank Redemption",
                        "release_date": "1994-09-23",
                        "overview": "Framed in the 1940s...",
                        "poster_path": "/shawshank.jpg",
                    }
                ]
            }
        if media_type == "tv":
            return {
                "results": [
                    {
                        "id": 1399,
                        "name": "Game of Thrones",
                        "first_air_date": "2011-04-17",
                        "overview": "Seven noble families...",
                        "poster_path": "/got.jpg",
                    }
                ]
            }
        return {"results": []}

    async def popular(self, media_type: str, page: int = 1) -> dict[str, Any]:
        return await self.trending(media_type, page=page)

    async def get_genres(self, media_type: str) -> dict[str, Any]:
        if media_type == "movie":
            return {
                "genres": [
                    {"id": 28, "name": "Action"},
                    {"id": 35, "name": "Comedy"},
                    {"id": 27, "name": "Horror"},
                    {"id": 36, "name": "History"},
                    {"id": 878, "name": "Science Fiction"},
                    {"id": 53, "name": "Thriller"},
                    {"id": 10752, "name": "War"},
                ]
            }
        return {
            "genres": [
                {"id": 10759, "name": "Action & Adventure"},
                {"id": 35, "name": "Comedy"},
                {"id": 18, "name": "Drama"},
                {"id": 9648, "name": "Mystery"},
                {"id": 10765, "name": "Sci-Fi & Fantasy"},
            ]
        }

    async def search_keywords(self, query: str, page: int = 1) -> dict[str, Any]:
        q = query.strip().lower()
        mapping = {
            "holiday": [{"id": 207317, "name": "holiday"}],
            "christmas": [{"id": 207317, "name": "christmas"}],
            "independence day": [{"id": 1612, "name": "independence day"}],
            "independence": [{"id": 1613, "name": "independence"}],
            "patriotism": [{"id": 1614, "name": "patriotism"}],
            "horror": [{"id": 315058, "name": "horror"}],
        }
        rows = mapping.get(q, [])
        return {"total_results": len(rows), "results": rows}

    async def discover(
        self, media_type: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        p = params or {}
        genres = str(p.get("with_genres") or "")
        keywords = str(p.get("with_keywords") or "")
        country = str(p.get("with_origin_country") or "")
        upcoming_movie_date = p.get("primary_release_date.gte")
        upcoming_tv_date = p.get("first_air_date.gte")

        if media_type == "movie" and upcoming_movie_date:
            return {
                "total_results": 1,
                "results": [
                    {
                        "id": 99910,
                        "title": "Future Blockbuster",
                        "release_date": "2027-07-16",
                        "overview": "Upcoming theatrical premiere.",
                        "poster_path": "/future_movie.jpg",
                    }
                ],
            }
        if media_type == "tv" and upcoming_tv_date:
            return {
                "total_results": 1,
                "results": [
                    {
                        "id": 99920,
                        "name": "Upcoming Sci-Fi Series",
                        "first_air_date": "2027-03-05",
                        "overview": "Upcoming series premiere.",
                        "poster_path": "/future_show.jpg",
                    }
                ],
            }

        if media_type == "movie":
            if "27" in genres.split(","):
                return {
                    "total_results": 1,
                    "results": [
                        {
                            "id": 766,
                            "title": "Evil Dead II",
                            "release_date": "1987-03-13",
                            "overview": "Ash Williams returns to the cabin.",
                            "poster_path": "/evildead2.jpg",
                        }
                    ],
                }
            if country == "IN":
                if "1612" in keywords:
                    return {
                        "total_results": 1,
                        "results": [
                            {
                                "id": 19404,
                                "title": "Rang De Basanti",
                                "release_date": "2006-01-26",
                                "overview": "Indian patriotic drama.",
                                "poster_path": "/rdb.jpg",
                            }
                        ],
                    }
                return {
                    "total_results": 1,
                    "results": [
                        {
                            "id": 20453,
                            "title": "Lagaan",
                            "release_date": "2001-06-15",
                            "overview": "Historical Indian sports drama.",
                            "poster_path": "/lagaan.jpg",
                        }
                    ],
                }
            if "207317" in keywords:
                return {
                    "total_results": 1,
                    "results": [
                        {
                            "id": 771,
                            "title": "Home Alone",
                            "release_date": "1990-11-16",
                            "overview": "Holiday family comedy.",
                            "poster_path": "/homealone.jpg",
                        }
                    ],
                }
        if media_type == "tv" and ("315058" in keywords or "207317" in keywords):
            return {
                "total_results": 1,
                "results": [
                    {
                        "id": 1400,
                        "name": "Seasonal Anthology",
                        "first_air_date": "2020-12-01",
                        "overview": "Themed series.",
                        "poster_path": "/seasonal.jpg",
                    }
                ],
            }
        return {"total_results": 0, "results": []}

    async def get_watch_providers(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        if media_type == "tv" and tmdb_id == 1399:
            return {
                "id": 1399,
                "results": {
                    "IN": {
                        "link": "https://www.themoviedb.org/tv/1399/watch?locale=IN",
                        "flatrate": [
                            {
                                "logo_path": "/jio.jpg",
                                "provider_id": 2336,
                                "provider_name": "JioHotstar",
                                "display_priority": 1,
                            }
                        ],
                    },
                    "US": {
                        "link": "https://www.themoviedb.org/tv/1399/watch?locale=US",
                        "flatrate": [
                            {
                                "logo_path": "/max.jpg",
                                "provider_id": 1899,
                                "provider_name": "Max",
                                "display_priority": 0,
                            }
                        ],
                        "buy": [
                            {
                                "logo_path": "/apple.jpg",
                                "provider_id": 2,
                                "provider_name": "Apple TV",
                                "display_priority": 4,
                            }
                        ],
                    },
                },
            }
        if media_type == "movie" and tmdb_id == 278:
            return {
                "id": 278,
                "results": {
                    "US": {
                        "link": "https://www.themoviedb.org/movie/278/watch?locale=US",
                        "rent": [
                            {
                                "logo_path": "/amazon.jpg",
                                "provider_id": 10,
                                "provider_name": "Amazon Video",
                                "display_priority": 1,
                            }
                        ],
                    }
                },
            }
        return {"id": tmdb_id, "results": {}}

    async def get_title_extras(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        if media_type == "movie" and tmdb_id == 278:
            return {
                "credits": {
                    "cast": [
                        {
                            "id": 504,
                            "name": "Tim Robbins",
                            "character": "Andy Dufresne",
                            "profile_path": "/robbins.jpg",
                        },
                        {
                            "id": 192,
                            "name": "Morgan Freeman",
                            "character": "Red",
                            "profile_path": "/freeman.jpg",
                        },
                    ],
                    "crew": [
                        {
                            "id": 4027,
                            "name": "Frank Darabont",
                            "job": "Director",
                            "department": "Directing",
                            "profile_path": "",
                        }
                    ],
                },
                "videos": {
                    "results": [
                        {
                            "id": "vid1",
                            "name": "Official Trailer",
                            "site": "YouTube",
                            "key": "PLl99DlL6b4",
                            "type": "Trailer",
                            "official": True,
                        }
                    ]
                },
                "recommendations": {
                    "results": [
                        {
                            "id": 766,
                            "title": "Evil Dead II",
                            "release_date": "1987-03-13",
                            "overview": "Cult horror.",
                            "poster_path": "/ed2.jpg",
                        }
                    ]
                },
                "similar": {"results": []},
            }
        if media_type == "tv" and tmdb_id == 1399:
            return {
                "created_by": [
                    {
                        "id": 9813,
                        "name": "David Benioff",
                        "profile_path": "",
                    }
                ],
                "aggregate_credits": {
                    "cast": [
                        {
                            "id": 1223786,
                            "name": "Emilia Clarke",
                            "roles": [{"character": "Daenerys Targaryen"}],
                            "profile_path": "/clarke.jpg",
                        }
                    ],
                    "crew": [],
                },
                "videos": {
                    "results": [
                        {
                            "id": "tvvid1",
                            "name": "Series Trailer",
                            "site": "YouTube",
                            "key": "rlR4PJn8b8I",
                            "type": "Trailer",
                            "official": True,
                        }
                    ]
                },
                "recommendations": {
                    "results": [
                        {
                            "id": 1400,
                            "name": "CatchUp Series",
                            "first_air_date": "2020-01-01",
                            "overview": "Multi-season series.",
                            "poster_path": "/catchup.jpg",
                        }
                    ]
                },
                "similar": {"results": []},
            }
        return {}


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    app.state._test_session_factory = session_factory
    async with session_factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    scrobble_router._use_memory_store_only = True
    scrobble_router._memory_scrobble_store.clear()

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_tmdb_client] = lambda: MockTMDBClient()
    app.dependency_overrides[get_session_factory] = lambda: app.state._test_session_factory
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()
