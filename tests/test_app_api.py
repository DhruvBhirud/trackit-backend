from typing import Any

import pytest
from httpx import AsyncClient


async def _register_and_login(client: AsyncClient) -> tuple[str, dict]:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": "testuser",
            "email": "user@example.com",
            "password": "StrongPassword123!",
            "display_name": "Test User",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    return data["access_token"], data["user"]


async def test_health(client: AsyncClient) -> None:
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_auth_and_oauth_apps(client: AsyncClient) -> None:
    token, user = await _register_and_login(client)
    assert user["username"] == "testuser"
    headers = {"Authorization": f"Bearer {token}"}

    me_resp = await client.get("/api/v1/auth/me", headers=headers)
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "user@example.com"

    # Login again (with accidental leading/trailing spaces on identifier)
    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "  testuser  ", "password": "StrongPassword123!"},
    )
    assert login_resp.status_code == 200

    # Blank / whitespace-only identifier or leading/trailing whitespace in password fails cleanly
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "   ", "password": "   "},
    )
    assert bad_login.status_code == 422

    bad_reg_pw = await client.post(
        "/api/v1/auth/register",
        json={
            "username": "  trimmed_user  ",
            "email": " trimmed@example.com ",
            "password": " StrongPassword123! ",
        },
    )
    assert bad_reg_pw.status_code == 422

    ok_trimmed_reg = await client.post(
        "/api/v1/auth/register",
        json={
            "username": "  trimmed_user  ",
            "email": " trimmed@example.com ",
            "password": "StrongPassword123!",
        },
    )
    assert ok_trimmed_reg.status_code == 201
    assert ok_trimmed_reg.json()["user"]["username"] == "trimmed_user"
    assert ok_trimmed_reg.json()["user"]["email"] == "trimmed@example.com"

    # Create OAuth app
    app_resp = await client.post(
        "/api/v1/auth/oauth-apps",
        headers=headers,
        json={
            "name": "Kodi Scrobbler",
            "description": "Living room media center",
            "redirect_uris": ["urn:ietf:wg:oauth:2.0:oob"],
        },
    )
    assert app_resp.status_code == 201
    created_app = app_resp.json()
    assert created_app["client_id"]
    assert created_app["client_secret"]

    list_resp = await client.get("/api/v1/auth/oauth-apps", headers=headers)
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 1
    assert len(list_resp.json()["items"]) == 1


async def test_catalog_import_and_watch_tracking(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    # Search TMDB mock
    search_resp = await client.get("/api/v1/catalog/search?q=game&page=1&limit=1")
    assert search_resp.status_code == 200
    s_page1 = search_resp.json()
    assert s_page1["total"] == 2
    assert s_page1["pages"] == 2
    assert s_page1["has_next"] is True
    assert len(s_page1["items"]) == 1

    # Import show & movie
    show_resp = await client.post("/api/v1/catalog/shows/1399/import", headers=headers)
    assert show_resp.status_code == 200
    show = show_resp.json()
    assert show["imdb_id"] == "tt0944947"
    assert show["tvdb_id"] == 121361
    assert show["slug"] == "game-of-thrones"

    # Season 1 has 2 aired episodes + 1 future unaired episode; Season 0 is specials
    season1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]
    ep1 = season1["episodes"][0]
    ep2 = season1["episodes"][1]

    # Watch episode 1 twice (rewatch) -> progress must be 50% (1/2 aired), not 100%
    w1 = await client.post(f"/api/v1/tracking/episodes/{ep1['id']}/watch", headers=headers)
    assert w1.status_code == 200
    assert w1.json()["progress_percent"] == 50.0

    w1_rewatch = await client.post(
        f"/api/v1/tracking/episodes/{ep1['id']}/watch", headers=headers
    )
    assert w1_rewatch.status_code == 200
    assert w1_rewatch.json()["progress_percent"] == 50.0

    # Next episode should be episode 2
    next_resp = await client.get(
        f"/api/v1/tracking/shows/{show['id']}/next-episode", headers=headers
    )
    assert next_resp.status_code == 200
    assert next_resp.json()["episode_number"] == 2

    # Watch episode 2 -> 100% completed (unaired episode 3 excluded from aired count)
    w2 = await client.post(f"/api/v1/tracking/episodes/{ep2['id']}/watch", headers=headers)
    assert w2.status_code == 200
    assert w2.json()["progress_percent"] == 100.0
    assert w2.json()["status"] == "completed"

    # Calling mark-all-watched on an already-completed show adds 0 duplicate plays
    w_all_again = await client.post(
        f"/api/v1/tracking/shows/{show['id']}/watch", headers=headers
    )
    assert w_all_again.status_code == 200
    assert w_all_again.json()["added"] == 0
    assert w_all_again.json()["progress_percent"] == 100.0

    # Movie import, watchlist, rating, stats
    movie_resp = await client.post("/api/v1/catalog/movies/278/import", headers=headers)
    assert movie_resp.status_code == 200
    movie = movie_resp.json()

    wl = await client.post(
        "/api/v1/tracking/watchlist",
        headers=headers,
        json={"item_type": "movie", "item_id": movie["id"]},
    )
    assert wl.status_code == 201

    rate = await client.post(
        "/api/v1/tracking/ratings",
        headers=headers,
        json={"item_type": "movie", "item_id": movie["id"], "rating": 10},
    )
    assert rate.status_code == 200

    # Watching the movie removes it from watchlist automatically
    mw = await client.post(f"/api/v1/tracking/movies/{movie['id']}/watch", headers=headers)
    assert mw.status_code == 200

    my_shows = await client.get(
        "/api/v1/tracking/my-shows?page=1&limit=12&status=completed&q=game", headers=headers
    )
    assert my_shows.status_code == 200
    ms_data = my_shows.json()
    assert ms_data["total"] == 1
    assert ms_data["items"][0]["progress"]["progress_percent"] == 100.0

    rate_show = await client.post(
        "/api/v1/tracking/ratings",
        headers=headers,
        json={"item_type": "show", "item_id": show["id"], "rating": 9},
    )
    assert rate_show.status_code == 200

    prog_resp = await client.get(
        f"/api/v1/tracking/shows/{show['id']}/progress", headers=headers
    )
    assert prog_resp.status_code == 200
    assert prog_resp.json()["rating"] == 9
    assert set(prog_resp.json()["watched_episode_ids"]) == {ep1["id"], ep2["id"]}

    del_show_rate = await client.delete(
        f"/api/v1/tracking/ratings?item_type=show&item_id={show['id']}",
        headers=headers,
    )
    assert del_show_rate.status_code == 200
    assert del_show_rate.json()["removed"] == 1

    prog_after_del = await client.get(
        f"/api/v1/tracking/shows/{show['id']}/progress", headers=headers
    )
    assert prog_after_del.status_code == 200
    assert prog_after_del.json()["rating"] is None

    my_movies = await client.get(
        "/api/v1/tracking/my-movies?page=1&limit=12&q=shaw", headers=headers
    )
    assert my_movies.status_code == 200
    mm_data = my_movies.json()
    assert mm_data["total"] == 1
    assert mm_data["items"][0]["plays"] == 1
    assert mm_data["items"][0]["rating"] == 10
    assert mm_data["items"][0]["movie"]["title"] == "The Shawshank Redemption"

    disc = await client.get("/api/v1/catalog/discover?media_type=movie&category=trending")
    assert disc.status_code == 200
    assert disc.json()["items"][0]["local_id"] == movie["id"]

    disc_tv = await client.get("/api/v1/catalog/discover?media_type=tv&category=trending")
    assert disc_tv.status_code == 200
    assert disc_tv.json()["items"][0]["local_id"] == show["id"]

    disc_all = await client.get("/api/v1/catalog/discover?media_type=all&category=trending")
    assert disc_all.status_code == 200
    assert {item["media_type"] for item in disc_all.json()["items"]} == {"movie", "tv"}

    wl_list = await client.get("/api/v1/tracking/watchlist", headers=headers)
    assert wl_list.status_code == 200
    assert wl_list.json()["total"] == 0

    stats = await client.get("/api/v1/stats/me", headers=headers)
    assert stats.status_code == 200
    s_data = stats.json()
    assert s_data["movies_watched"] == 1
    assert s_data["episodes_watched"] == 3  # includes rewatch play
    assert s_data["shows_completed"] == 1
    assert s_data["ratings_count"] == 1

    # Watch providers (Where to Watch) via TMDB
    show_wp_us = await client.get(
        f"/api/v1/catalog/shows/{show['id']}/watch-providers?region=us"
    )
    assert show_wp_us.status_code == 200
    wp_us = show_wp_us.json()
    assert wp_us["region"] == "US"
    assert wp_us["available_regions"] == ["IN", "US"]
    assert wp_us["flatrate"][0]["provider_name"] == "Max"
    assert wp_us["buy"][0]["provider_name"] == "Apple TV"

    show_wp_in = await client.get(
        f"/api/v1/catalog/shows/{show['id']}/watch-providers?region=IN"
    )
    assert show_wp_in.status_code == 200
    assert show_wp_in.json()["flatrate"][0]["provider_name"] == "JioHotstar"

    movie_wp = await client.get(
        f"/api/v1/catalog/movies/{movie['id']}/watch-providers?region=US"
    )
    assert movie_wp.status_code == 200
    assert movie_wp.json()["rent"][0]["provider_name"] == "Amazon Video"


async def test_episode_watch_catchup_options(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    show = (
        await client.post("/api/v1/catalog/shows/1400/import", headers=headers)
    ).json()
    s1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]
    s2 = [s for s in show["seasons"] if s["tmdb_season_number"] == 2][0]

    # Mark S1E1 already watched so catch-up doesn't double-count it
    await client.post(
        f"/api/v1/tracking/episodes/{s1['episodes'][0]['id']}/watch", headers=headers
    )

    # Mark S2E2 with previous episodes in season 2 ONLY -> S2E1 + S2E2 (2 added, total 3/4 = 75%)
    w_s2 = await client.post(
        f"/api/v1/tracking/episodes/{s2['episodes'][1]['id']}/watch",
        headers=headers,
        json={"mark_previous_in_season": True, "mark_previous_seasons": False},
    )
    assert w_s2.status_code == 200
    assert w_s2.json()["added"] == 2
    assert w_s2.json()["progress_percent"] == 75.0

    # Unwatch S2E2, then mark S2E2 with previous season too -> fills S1E2 as well (100%)
    await client.delete(
        f"/api/v1/tracking/episodes/{s2['episodes'][1]['id']}/watch", headers=headers
    )
    w_all = await client.post(
        f"/api/v1/tracking/episodes/{s2['episodes'][1]['id']}/watch",
        headers=headers,
        json={"mark_previous_in_season": True, "mark_previous_seasons": True},
    )
    assert w_all.status_code == 200
    assert w_all.json()["added"] == 2  # S1E2 + S2E2 (S1E1 and S2E1 skipped cleanly)
    assert w_all.json()["progress_percent"] == 100.0

    # Per-season rewatch adds another play for every episode in Season 1
    rewatch_s1 = await client.post(
        f"/api/v1/tracking/seasons/{s1['id']}/watch",
        headers=headers,
        json={"rewatch": True},
    )
    assert rewatch_s1.status_code == 200
    assert rewatch_s1.json()["added"] == 2

    prog = (
        await client.get(f"/api/v1/tracking/shows/{show['id']}/progress", headers=headers)
    ).json()
    assert prog["episode_plays"][str(s1["episodes"][0]["id"])] == 2
    assert prog["episode_plays"][str(s1["episodes"][1]["id"])] == 2
    assert prog["episode_plays"][str(s2["episodes"][0]["id"])] == 1

    # Bulk unwatch a single season (Season 1)
    unwatch_s1 = await client.delete(
        f"/api/v1/tracking/seasons/{s1['id']}/watch", headers=headers
    )
    assert unwatch_s1.status_code == 200
    assert unwatch_s1.json()["removed"] == 4  # 2 episodes x 2 plays each
    assert unwatch_s1.json()["progress_percent"] == 50.0  # Season 2 still watched

    # Bulk unwatch all seasons on the show
    unwatch_all = await client.delete(
        f"/api/v1/tracking/shows/{show['id']}/watch", headers=headers
    )
    assert unwatch_all.status_code == 200
    assert unwatch_all.json()["removed"] == 2  # Season 2 episodes
    assert unwatch_all.json()["progress_percent"] == 0.0
    assert unwatch_all.json()["status"] == "plan_to_watch"


async def test_smart_category_search_and_discover_filters(client: AsyncClient) -> None:
    # Genres endpoint exposes movie & TV genres
    genres_resp = await client.get("/api/v1/catalog/genres")
    assert genres_resp.status_code == 200
    genres_data = genres_resp.json()
    assert any(g["name"] == "Horror" for g in genres_data["movie"])
    assert any(g["name"] == "Sci-Fi & Fantasy" for g in genres_data["tv"])

    # Category search: "horror movies" routes to TMDB /discover/movie with Horror genre
    horror_resp = await client.get("/api/v1/catalog/search?q=horror+movies&media_type=multi")
    assert horror_resp.status_code == 200
    horror_items = horror_resp.json()["items"]
    assert len(horror_items) == 1
    assert horror_items[0]["tmdb_id"] == 766
    assert horror_items[0]["media_type"] == "movie"

    # Explicit "movies" query returns empty on explicit media_type=tv section
    horror_tv_resp = await client.get("/api/v1/catalog/search?q=horror+movies&media_type=tv")
    assert horror_tv_resp.status_code == 200
    assert horror_tv_resp.json()["total"] == 0

    # Theme search: "holiday movies" resolves TMDB keyword IDs + discovers holiday titles
    holiday_resp = await client.get("/api/v1/catalog/search?q=holiday+movies&media_type=multi")
    assert holiday_resp.status_code == 200
    assert holiday_resp.json()["items"][0]["title"] == "Home Alone"

    # Combined country + theme search returns keyword hit + sparse broad fallback
    ind_resp = await client.get(
        "/api/v1/catalog/search?q=independence+day+movies+india&media_type=movie"
    )
    assert ind_resp.status_code == 200
    ind_titles = [it["title"] for it in ind_resp.json()["items"]]
    assert "Rang De Basanti" in ind_titles
    assert "Lagaan" in ind_titles

    # Plain title queries ("Independence Day", "Scary Movie") still use normal title search
    title_resp = await client.get("/api/v1/catalog/search?q=Independence+Day&media_type=movie")
    assert title_resp.status_code == 200
    assert title_resp.json()["items"][0]["tmdb_id"] == 278  # mock search_movies

    scary_resp = await client.get("/api/v1/catalog/search?q=Scary+Movie&media_type=movie")
    assert scary_resp.status_code == 200
    assert scary_resp.json()["items"][0]["tmdb_id"] == 278

    # Discover endpoint with explicit filters (genre / country / theme / sort)
    disc_horror = await client.get(
        "/api/v1/catalog/discover?media_type=movie&genre=Horror&sort=top_rated"
    )
    assert disc_horror.status_code == 200
    assert disc_horror.json()["items"][0]["tmdb_id"] == 766

    disc_ind = await client.get(
        "/api/v1/catalog/discover?media_type=movie&country=IN&theme=independence+day"
    )
    assert disc_ind.status_code == 200
    assert any(it["title"] == "Rang De Basanti" for it in disc_ind.json()["items"])

    # Cross-mapping Horror onto TV discover via keyword fallback
    disc_tv_horror = await client.get(
        "/api/v1/catalog/discover?media_type=tv&genre=Horror"
    )
    assert disc_tv_horror.status_code == 200
    assert disc_tv_horror.json()["items"][0]["media_type"] == "tv"

    # Dedicated upcoming discover returns movies & shows with exact release_date
    disc_upcoming = await client.get("/api/v1/catalog/discover?media_type=all&category=upcoming")
    assert disc_upcoming.status_code == 200
    up_items = disc_upcoming.json()["items"]
    assert len(up_items) == 2
    by_type = {it["media_type"]: it for it in up_items}
    assert by_type["movie"]["title"] == "Future Blockbuster"
    assert by_type["movie"]["release_date"] == "2027-07-16"
    assert by_type["tv"]["title"] == "Upcoming Sci-Fi Series"
    assert by_type["tv"]["release_date"] == "2027-03-05"

    # Smart search supports "upcoming movies" as well
    up_search = await client.get("/api/v1/catalog/search?q=upcoming+movies&media_type=multi")
    assert up_search.status_code == 200
    assert up_search.json()["items"][0]["title"] == "Future Blockbuster"
    assert up_search.json()["items"][0]["release_date"] == "2027-07-16"


async def test_user_custom_tmdb_api_key_and_fallback(
    client: AsyncClient, db_session
) -> None:
    import httpx
    from starlette.requests import Request

    from app.config import get_settings
    from app.deps import get_tmdb_client
    from app.services.tmdb_client import TMDBClient, TMDBError

    token, user = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}
    assert user["has_custom_tmdb_api_key"] is False
    assert user["tmdb_api_key_masked"] is None

    # Save custom TMDB key -> masked in response, encrypted in DB
    save_resp = await client.patch(
        "/api/v1/auth/me",
        headers=headers,
        json={"tmdb_api_key": "  user_key_abcd9876  "},
    )
    assert save_resp.status_code == 200
    saved = save_resp.json()
    assert saved["has_custom_tmdb_api_key"] is True
    assert saved["tmdb_api_key_masked"] == "••••9876"

    # Unrelated PATCH /auth/me preserves the custom key
    patch_name = await client.patch(
        "/api/v1/auth/me",
        headers=headers,
        json={"display_name": "Updated Name"},
    )
    assert patch_name.status_code == 200
    assert patch_name.json()["display_name"] == "Updated Name"
    assert patch_name.json()["has_custom_tmdb_api_key"] is True
    assert patch_name.json()["tmdb_api_key_masked"] == "••••9876"

    # Verify dependency builds per-user TMDBClient with main server fallback
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/catalog/search",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    req = Request(scope)
    from fastapi.security import HTTPAuthorizationCredentials

    resolved_client = await get_tmdb_client(
        req,
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        db_session,
    )
    assert resolved_client.api_key == "user_key_abcd9876"
    assert resolved_client.fallback_api_key == get_settings().tmdb_api_key

    # Verify TMDBClient uses user key first, and falls back to main key on 401/expired
    seen_calls: list[tuple[str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append(
            (request.url.params.get("api_key"), request.headers.get("Authorization"))
        )
        api_key = request.url.params.get("api_key")
        if api_key == "valid_user_key":
            return httpx.Response(200, json={"results": [{"id": 1, "title": "User Key Hit"}]})
        if api_key == "expired_user_key":
            return httpx.Response(401, json={"status_message": "Invalid API key"})
        if api_key == "main_server_key":
            return httpx.Response(200, json={"results": [{"id": 2, "title": "Fallback Hit"}]})
        return httpx.Response(404, json={"status_message": "Not found"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://mock.tmdb"
    ) as http_client:
        # 1. Valid custom key succeeds without touching main server key
        ok_client = TMDBClient(
            api_key="valid_user_key",
            base_url="https://mock.tmdb",
            fallback_api_key="main_server_key",
            http_client=http_client,
        )
        ok_res = await ok_client.search_movies("test_valid")
        assert ok_res["results"][0]["title"] == "User Key Hit"
        assert seen_calls == [("valid_user_key", None)]

        # 2. Expired custom key (401) automatically falls back to main server key
        seen_calls.clear()
        fb_client = TMDBClient(
            api_key="expired_user_key",
            base_url="https://mock.tmdb",
            fallback_api_key="main_server_key",
            http_client=http_client,
        )
        fb_res = await fb_client.search_movies("test_fallback")
        assert fb_res["results"][0]["title"] == "Fallback Hit"
        assert seen_calls == [("expired_user_key", None), ("main_server_key", None)]

        # 3. Testing expired key directly without fallback reports invalid
        valid, detail = await fb_client.test_credentials()
        assert valid is False
        assert "401" in detail

        # 4. 404 resource error does not trigger extra fallback retry
        seen_calls.clear()
        not_found_client = TMDBClient(
            api_key="missing_item_key",
            base_url="https://mock.tmdb",
            fallback_api_key="main_server_key",
            http_client=http_client,
        )
        try:
            await not_found_client.get_movie(999999)
            raise AssertionError("Expected TMDBError for 404")
        except TMDBError as exc:
            assert "404" in str(exc) or "not found" in str(exc).lower()
        assert len(seen_calls) == 1

    # Clearing custom key reverts user to server default
    clear_resp = await client.patch(
        "/api/v1/auth/me",
        headers=headers,
        json={"tmdb_api_key": None},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["has_custom_tmdb_api_key"] is False
    assert clear_resp.json()["tmdb_api_key_masked"] is None


async def test_access_token_is_indefinite_by_default(client: AsyncClient, monkeypatch) -> None:
    from jose import jwt as jose_jwt

    from app.config import Settings, get_settings

    assert Settings(_env_file=None).access_token_expire_minutes == 0

    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "0")
    get_settings.cache_clear()
    try:
        reg = await client.post(
            "/api/v1/auth/register",
            json={
                "username": "forever_user",
                "email": "forever@example.com",
                "password": "password123",
            },
        )
        assert reg.status_code == 201
        token = reg.json()["access_token"]
        s = get_settings()
        claims = jose_jwt.decode(token, s.secret_key, algorithms=[s.algorithm])
        assert "exp" not in claims
        assert claims["type"] == "app_access"
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_up_next_and_hide_unhide_show(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    # Import two shows: 1399 (Game of Thrones) and 1400
    show1 = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()
    show2 = (await client.post("/api/v1/catalog/shows/1400/import", headers=headers)).json()

    s1_show1 = [s for s in show1["seasons"] if s["tmdb_season_number"] == 1][0]
    s1_show2 = [s for s in show2["seasons"] if s["tmdb_season_number"] == 1][0]

    # Empty Up Next before watching anything
    up0 = await client.get("/api/v1/tracking/up-next", headers=headers)
    assert up0.status_code == 200
    assert up0.json()["total"] == 0

    # Watch S1E1 of show1 at an older timestamp, then S1E1 of show2 more recently
    w1 = await client.post(
        f"/api/v1/tracking/episodes/{s1_show1['episodes'][0]['id']}/watch",
        headers=headers,
        json={"watched_at": "2026-12-01T10:00:00Z"},
    )
    assert w1.status_code == 200

    w2 = await client.post(
        f"/api/v1/tracking/episodes/{s1_show2['episodes'][0]['id']}/watch",
        headers=headers,
        json={"watched_at": "2026-12-02T10:00:00Z"},
    )
    assert w2.status_code == 200

    # Up Next returns both shows sorted by last_watched descending (show2 then show1)
    up1 = await client.get("/api/v1/tracking/up-next", headers=headers)
    assert up1.status_code == 200
    up1_data = up1.json()
    assert up1_data["total"] == 2
    assert [item["show"]["id"] for item in up1_data["items"]] == [show2["id"], show1["id"]]
    assert up1_data["items"][0]["progress"]["next_episode"]["episode_number"] == 2
    assert up1_data["items"][0]["progress"]["hidden"] is False

    # Hide/Drop show2
    hide_resp = await client.post(f"/api/v1/tracking/shows/{show2['id']}/hide", headers=headers)
    assert hide_resp.status_code == 200
    assert hide_resp.json()["hidden"] is True

    # Up Next now excludes dropped show2
    up2 = await client.get("/api/v1/tracking/up-next", headers=headers)
    assert up2.status_code == 200
    assert [item["show"]["id"] for item in up2.json()["items"]] == [show1["id"]]

    # my-shows excludes hidden by default, includes under status=hidden or include_hidden=true
    my_default = await client.get("/api/v1/tracking/my-shows", headers=headers)
    assert [item["show"]["id"] for item in my_default.json()["items"]] == [show1["id"]]

    my_hidden = await client.get("/api/v1/tracking/my-shows?status=hidden", headers=headers)
    assert my_hidden.status_code == 200
    assert [item["show"]["id"] for item in my_hidden.json()["items"]] == [show2["id"]]
    assert my_hidden.json()["items"][0]["progress"]["hidden"] is True

    prog2 = await client.get(f"/api/v1/tracking/shows/{show2['id']}/progress", headers=headers)
    assert prog2.status_code == 200
    assert prog2.json()["hidden"] is True

    # Unhide/Restore show2
    unhide_resp = await client.delete(f"/api/v1/tracking/shows/{show2['id']}/hide", headers=headers)
    assert unhide_resp.status_code == 200
    assert unhide_resp.json()["hidden"] is False

    up3 = await client.get("/api/v1/tracking/up-next", headers=headers)
    assert [item["show"]["id"] for item in up3.json()["items"]] == [show2["id"], show1["id"]]

    # Completing show1 removes it from Up Next (no next aired episode left)
    await client.post(
        f"/api/v1/tracking/episodes/{s1_show1['episodes'][1]['id']}/watch",
        headers=headers,
    )
    up4 = await client.get("/api/v1/tracking/up-next", headers=headers)
    assert [item["show"]["id"] for item in up4.json()["items"]] == [show2["id"]]


async def test_personal_calendar_and_ics_feed(client: AsyncClient, db_session) -> None:
    from datetime import date, timedelta

    from sqlalchemy import update

    from app.models import Episode, Movie

    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    # Import GoT (1399) + CatchUp (1400) + Movie (278)
    got = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()
    catchup = (await client.post("/api/v1/catalog/shows/1400/import", headers=headers)).json()
    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=headers)).json()

    got_s1 = [s for s in got["seasons"] if s["tmdb_season_number"] == 1][0]
    ep_got_1 = got_s1["episodes"][0]
    ep_got_future = got_s1["episodes"][2]
    catchup_s1 = [s for s in catchup["seasons"] if s["tmdb_season_number"] == 1][0]

    # Watch GoT S1E1 (tracked) and watchlist CatchUp + Movie 278
    await client.post(
        f"/api/v1/tracking/episodes/{ep_got_1['id']}/watch", headers=headers
    )
    await client.post(
        "/api/v1/tracking/watchlist",
        headers=headers,
        json={"item_type": "show", "item_id": catchup["id"]},
    )
    await client.post(
        "/api/v1/tracking/watchlist",
        headers=headers,
        json={"item_type": "movie", "item_id": movie["id"]},
    )

    # Set future GoT episode to Tomorrow and watchlisted Movie release to Tomorrow + 1
    today = date.today()
    tomorrow = today + timedelta(days=1)
    day_after = today + timedelta(days=2)
    await db_session.execute(
        update(Episode).where(Episode.id == ep_got_future["id"]).values(air_date=tomorrow)
    )
    await db_session.execute(
        update(Episode)
        .where(Episode.id == catchup_s1["episodes"][0]["id"])
        .values(air_date=tomorrow)
    )
    await db_session.execute(
        update(Movie).where(Movie.id == movie["id"]).values(release_date=day_after)
    )
    await db_session.commit()

    # Fetch calendar covering today..today+6
    cal = await client.get(
        f"/api/v1/calendar?start_date={today.isoformat()}&days=7",
        headers=headers,
    )
    assert cal.status_code == 200
    data = cal.json()
    assert data["total_episodes"] == 2
    assert data["total_movies"] == 1
    assert data["feed_path"].startswith("/api/v1/calendar/feed.ics?token=")
    assert [g["date"] for g in data["dates"]] == [tomorrow.isoformat(), day_after.isoformat()]
    assert len(data["dates"][0]["episodes"]) == 2
    assert data["dates"][1]["movies"][0]["movie"]["id"] == movie["id"]

    # Historical window shows watched state accurately
    hist_cal = await client.get(
        "/api/v1/calendar?start_date=2011-04-16&days=10",
        headers=headers,
    )
    assert hist_cal.status_code == 200
    h_ep = hist_cal.json()["dates"][0]["episodes"][0]
    assert h_ep["watched"] is True

    # Dropping GoT excludes it from calendar & feed.ics
    await client.post(f"/api/v1/tracking/shows/{got['id']}/hide", headers=headers)
    cal_after_hide = await client.get(
        f"/api/v1/calendar?start_date={today.isoformat()}&days=7",
        headers=headers,
    )
    assert cal_after_hide.json()["total_episodes"] == 1
    assert cal_after_hide.json()["dates"][0]["episodes"][0]["show"]["id"] == catchup["id"]

    # app_access JWT must be rejected on feed.ics
    bad_feed = await client.get(f"/api/v1/calendar/feed.ics?token={token}")
    assert bad_feed.status_code == 401

    # Valid tokenized .ics feed returns RFC 5545 calendar without auth header
    feed_resp = await client.get(data["feed_path"])
    assert feed_resp.status_code == 200
    assert feed_resp.headers["content-type"].startswith("text/calendar")
    assert "BEGIN:VCALENDAR" in feed_resp.text
    assert "CatchUp Series S01E01" in feed_resp.text
    assert "The Shawshank Redemption (Movie Release)" in feed_resp.text
    assert "Game of Thrones S01E03" not in feed_resp.text


async def test_rich_title_details_cast_trailers_and_similar(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=headers)).json()
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()
    # Import Evil Dead II so it resolves local_id in similar titles
    ed2 = (await client.post("/api/v1/catalog/movies/766/import", headers=headers)).json()

    m_detail = await client.get(f"/api/v1/catalog/movies/{movie['id']}", headers=headers)
    assert m_detail.status_code == 200
    m_data = m_detail.json()
    assert [c["name"] for c in m_data["cast"]] == ["Tim Robbins", "Morgan Freeman"]
    assert m_data["crew"][0]["name"] == "Frank Darabont"
    assert m_data["crew"][0]["job"] == "Director"
    assert m_data["trailers"][0]["url"] == "https://www.youtube.com/watch?v=PLl99DlL6b4"
    assert m_data["similar"][0]["tmdb_id"] == 766
    assert m_data["similar"][0]["local_id"] == ed2["id"]

    s_detail = await client.get(f"/api/v1/catalog/shows/{show['id']}", headers=headers)
    assert s_detail.status_code == 200
    s_data = s_detail.json()
    assert s_data["cast"][0]["name"] == "Emilia Clarke"
    assert s_data["cast"][0]["character"] == "Daenerys Targaryen"
    assert s_data["crew"][0]["name"] == "David Benioff"
    assert s_data["crew"][0]["job"] == "Creator"
    assert s_data["trailers"][0]["url"] == "https://www.youtube.com/watch?v=rlR4PJn8b8I"
    assert s_data["similar"][0]["tmdb_id"] == 1400


async def test_watch_history_timeline_backdate_edit_and_delete(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=headers)).json()
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()
    s1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]
    ep1_id = s1["episodes"][0]["id"]

    # Backdate movie watch + log two plays of ep1
    m_watch = await client.post(
        f"/api/v1/tracking/movies/{movie['id']}/watch",
        headers=headers,
        json={"watched_at": "2024-05-10T18:30:00Z"},
    )
    assert m_watch.status_code == 200

    e_watch1 = await client.post(
        f"/api/v1/tracking/episodes/{ep1_id}/watch",
        headers=headers,
        json={"watched_at": "2025-01-01T12:00:00Z"},
    )
    e_watch2 = await client.post(
        f"/api/v1/tracking/episodes/{ep1_id}/watch",
        headers=headers,
        json={"watched_at": "2026-02-02T14:00:00Z"},
    )
    assert e_watch1.status_code == 200
    assert e_watch2.status_code == 200
    ep_hist_id_1 = e_watch1.json()["history_id"]

    # Chronological timeline (newest first)
    hist_all = await client.get("/api/v1/tracking/history?page=1&limit=10", headers=headers)
    assert hist_all.status_code == 200
    all_data = hist_all.json()
    assert all_data["total"] == 3
    assert all_data["items"][0]["watched_at"].startswith("2026-02-02")
    assert all_data["items"][0]["show"]["id"] == show["id"]
    assert all_data["items"][2]["movie"]["id"] == movie["id"]
    assert all_data["items"][2]["watched_at"].startswith("2024-05-10")

    # Search + type filters
    hist_mov = await client.get(
        "/api/v1/tracking/history?item_type=movie&q=Shawshank", headers=headers
    )
    assert hist_mov.status_code == 200
    assert hist_mov.json()["total"] == 1

    # Edit watched_at on earlier episode play so it becomes the latest play
    patch_resp = await client.patch(
        f"/api/v1/tracking/history/{ep_hist_id_1}",
        headers=headers,
        json={"watched_at": "2026-06-15T20:00:00Z"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["watched_at"].startswith("2026-06-15")

    prog = (
        await client.get(f"/api/v1/tracking/shows/{show['id']}/progress", headers=headers)
    ).json()
    assert prog["last_watched_at"].startswith("2026-06-15")

    # Deleting 1 specific rewatch play leaves the other episode play intact (still 50% progress)
    del_resp = await client.delete(
        f"/api/v1/tracking/history/{ep_hist_id_1}", headers=headers
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["removed"] == 1

    prog_after = (
        await client.get(f"/api/v1/tracking/shows/{show['id']}/progress", headers=headers)
    ).json()
    assert prog_after["episodes_watched"] == 1
    assert prog_after["episode_plays"][str(ep1_id)] == 1


async def test_custom_lists_crud_reorder_and_privacy(client: AsyncClient) -> None:
    token1, user1 = await _register_and_login(client)
    headers1 = {"Authorization": f"Bearer {token1}"}

    reg2 = await client.post(
        "/api/v1/auth/register",
        json={
            "username": "secondviewer",
            "email": "second@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg2.status_code == 201
    headers2 = {"Authorization": f"Bearer {reg2.json()['access_token']}"}

    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=headers1)).json()
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers1)).json()

    # Create a public list and a private list
    pub_resp = await client.post(
        "/api/v1/lists",
        headers=headers1,
        json={"name": "Weekend Picks", "description": "Must-watch classics", "is_public": True},
    )
    assert pub_resp.status_code == 201
    pub_list = pub_resp.json()

    priv_resp = await client.post(
        "/api/v1/lists",
        headers=headers1,
        json={"name": "Secret Drafts", "is_public": False},
    )
    assert priv_resp.status_code == 201
    priv_list = priv_resp.json()

    # Add movie & show to public list
    add_m = await client.post(
        f"/api/v1/lists/{pub_list['id']}/items",
        headers=headers1,
        json={"item_type": "movie", "item_id": movie["id"], "notes": "Top #1"},
    )
    assert add_m.status_code == 201
    m_item_id = add_m.json()["id"]

    add_s = await client.post(
        f"/api/v1/lists/{pub_list['id']}/items",
        headers=headers1,
        json={"item_type": "show", "item_id": show["id"]},
    )
    assert add_s.status_code == 201
    s_item_id = add_s.json()["id"]

    # Membership lookup on GET /lists
    mem = await client.get(
        f"/api/v1/lists?item_type=movie&item_id={movie['id']}", headers=headers1
    )
    assert mem.status_code == 200
    by_id = {lst["id"]: lst for lst in mem.json()}
    assert by_id[pub_list["id"]]["contains_item"] is True
    assert by_id[priv_list["id"]]["contains_item"] is False

    # Reorder items (show first, movie second)
    reordered = await client.put(
        f"/api/v1/lists/{pub_list['id']}/reorder",
        headers=headers1,
        json={"item_ids": [s_item_id, m_item_id]},
    )
    assert reordered.status_code == 200
    assert [it["id"] for it in reordered.json()["items"]] == [s_item_id, m_item_id]

    # Public user profile exposes only public lists to another viewer
    user_lists = await client.get(
        f"/api/v1/lists/users/{user1['username']}", headers=headers2
    )
    assert user_lists.status_code == 200
    assert [lst["id"] for lst in user_lists.json()] == [pub_list["id"]]

    # Private list blocked to non-owner
    blocked_priv = await client.get(f"/api/v1/lists/{priv_list['id']}", headers=headers2)
    assert blocked_priv.status_code == 403

    # Update privacy and delete item & list cleanly
    patched = await client.patch(
        f"/api/v1/lists/{pub_list['id']}",
        headers=headers1,
        json={"name": "Weekend Classics", "is_public": False},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Weekend Classics"
    assert patched.json()["is_public"] is False

    del_item = await client.delete(
        f"/api/v1/lists/{pub_list['id']}/items/{s_item_id}", headers=headers1
    )
    assert del_item.status_code == 204

    del_list = await client.delete(f"/api/v1/lists/{priv_list['id']}", headers=headers1)
    assert del_list.status_code == 204


async def test_on_demand_suitability_and_parent_safe_discover(
    client: AsyncClient, monkeypatch
) -> None:
    import httpx

    from app.config import get_settings
    from app.services import suitability_service

    suitability_service.clear_dtdd_caches()
    fake_redis_store: dict[str, str] = {}

    class FakeRedis:
        async def get(self, key: str):
            return fake_redis_store.get(key)

        async def set(self, key: str, value: str, ex=None):
            fake_redis_store[key] = value
            return True

    monkeypatch.setattr(suitability_service, "get_redis", lambda: FakeRedis())
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=headers)).json()
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()

    dtdd_requests: list[str] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aclose(self):
            return None

        async def get(self, url: str, params=None, headers=None):
            dtdd_requests.append(f"{url}?{params}")
            if url == "/dddsearch":
                return httpx.Response(
                    200,
                    json={"items": [{"id": 505, "imdbId": "tt0111161"}]},
                )
            if url == "/media/505":
                if params and params.get("index1") == 1 and params.get("index2") == 2:
                    return httpx.Response(
                        200,
                        json={
                            "topicItemStats": [
                                {"yesSum": 14, "noSum": 2, "topic": {"name": "Nudity"}},
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "topicItemStats": [
                            {
                                "yesSum": 18,
                                "noSum": 1,
                                "topic": {"name": "Gore and graphic violence"},
                            },
                            {"yesSum": 1, "noSum": 10, "topic": {"name": "Nudity"}},
                        ]
                    },
                )
            return httpx.Response(404, json={})

    monkeypatch.setenv("DTDD_API_KEY", "fake-dtdd-key")
    get_settings.cache_clear()
    monkeypatch.setattr(suitability_service.httpx, "AsyncClient", FakeAsyncClient)

    try:
        # Opening normal movie/show detail views must NOT hit DTDD!
        m_detail = await client.get(f"/api/v1/catalog/movies/{movie['id']}", headers=headers)
        s_detail = await client.get(f"/api/v1/catalog/shows/{show['id']}", headers=headers)
        assert m_detail.status_code == 200
        assert s_detail.status_code == 200
        assert dtdd_requests == []

        # Explicitly clicking "Reveal" hits /suitability -> queries DTDD + combines TMDB
        m_suit = await client.get(f"/api/v1/catalog/movies/{movie['id']}/suitability")
        assert m_suit.status_code == 200
        m_data = m_suit.json()
        assert "dtdd" in m_data["sources"]
        assert "tmdb" in m_data["sources"]
        assert any(w["category"] == "violence_gore" for w in m_data["warnings"])
        assert len(dtdd_requests) == 2

        # Repeated reveal uses cached DTDD data -> zero extra DTDD HTTP requests
        m_suit_cached = await client.get(f"/api/v1/catalog/movies/{movie['id']}/suitability")
        assert m_suit_cached.status_code == 200
        assert len(dtdd_requests) == 2

        # Episode-level reveal sends index1 & index2 on DTDD /media/{id}
        ep_suit = await client.get(
            f"/api/v1/catalog/shows/{show['id']}/suitability?season=1&episode=2"
        )
        assert ep_suit.status_code == 200
        ep_data = ep_suit.json()
        assert ep_data["verdict"] == "unsafe"
        assert ep_data["safe_with_parents"] is False
        assert any(w["category"] == "sex_nudity" for w in ep_data["warnings"])

        # Discover Parent-Safe filter succeeds cleanly
        safe_disc = await client.get("/api/v1/catalog/discover?media_type=movie&parent_safe=true")
        assert safe_disc.status_code == 200
    finally:
        monkeypatch.delenv("DTDD_API_KEY", raising=False)
        get_settings.cache_clear()
        suitability_service.clear_dtdd_caches()


async def test_rich_stats_breakdown_and_year_in_review(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    m1 = (await client.post("/api/v1/catalog/movies/278/import", headers=headers)).json()
    m2 = (await client.post("/api/v1/catalog/movies/766/import", headers=headers)).json()
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=headers)).json()
    s1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]

    # Log consecutive days in 2025 + one play in 2024
    await client.post(
        f"/api/v1/tracking/movies/{m1['id']}/watch",
        headers=headers,
        json={"watched_at": "2025-07-10T20:00:00Z"},
    )
    await client.post(
        f"/api/v1/tracking/episodes/{s1['episodes'][0]['id']}/watch",
        headers=headers,
        json={"watched_at": "2025-07-11T20:00:00Z"},
    )
    await client.post(
        f"/api/v1/tracking/episodes/{s1['episodes'][1]['id']}/watch",
        headers=headers,
        json={"watched_at": "2025-07-12T20:00:00Z"},
    )
    await client.post(
        f"/api/v1/tracking/movies/{m2['id']}/watch",
        headers=headers,
        json={"watched_at": "2024-03-05T19:00:00Z"},
    )

    stats_res = await client.get("/api/v1/stats/me", headers=headers)
    assert stats_res.status_code == 200
    stats = stats_res.json()
    assert stats["movies_watched"] == 2
    assert stats["episodes_watched"] == 2
    assert 2025 in stats["available_years"]
    assert 2024 in stats["available_years"]
    assert len(stats["monthly_watch_time"]) == 12
    assert {d["name"] for d in stats["release_decades"]} >= {"1980s", "1990s", "2010s"}

    y2025_res = await client.get("/api/v1/stats/me/year/2025", headers=headers)
    assert y2025_res.status_code == 200
    y2025 = y2025_res.json()
    assert y2025["year"] == 2025
    assert y2025["movies_watched"] == 1
    assert y2025["episodes_watched"] == 2
    assert y2025["unique_shows_watched"] == 1
    assert y2025["active_days"] == 3
    assert y2025["longest_streak_days"] == 3
    assert len(y2025["monthly_watch_time"]) == 12
    assert y2025["top_month"]["month"] == "2025-07"
    assert y2025["top_movies"][0]["title"] == "The Shawshank Redemption"
    assert y2025["top_shows"][0]["title"] == "Game of Thrones"
    assert y2025["top_shows"][0]["plays"] == 2


async def test_user_streaming_subscriptions_and_provider_catalog(client: AsyncClient) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    cat_res = await client.get("/api/v1/catalog/providers?region=IN")
    assert cat_res.status_code == 200
    providers = cat_res.json()
    assert len(providers) > 0
    assert any(p["provider_name"] == "Netflix" for p in providers)

    patch_res = await client.patch(
        "/api/v1/auth/me",
        headers=headers,
        json={
            "watch_region": "in",
            "streaming_subscriptions": [
                {"provider_id": 8, "provider_name": "Netflix", "logo_path": "/netflix.jpg"},
                {"provider_id": 122, "provider_name": "JioHotstar", "logo_path": "/hotstar.jpg"},
                {"provider_id": 8, "provider_name": "Netflix", "logo_path": "/netflix.jpg"},
            ],
        },
    )
    assert patch_res.status_code == 200
    u = patch_res.json()
    assert u["watch_region"] == "IN"
    assert [s["provider_id"] for s in u["streaming_subscriptions"]] == [8, 122]

    me_res = await client.get("/api/v1/auth/me", headers=headers)
    assert me_res.status_code == 200
    assert len(me_res.json()["streaming_subscriptions"]) == 2

    disc_res = await client.get(
        "/api/v1/catalog/discover?media_type=movie&my_subscriptions=true",
        headers=headers,
    )
    assert disc_res.status_code == 200


async def test_on_the_fly_tmdb_detail_checks_db_then_imports(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import MockTMDBClient

    movie_calls = 0
    show_calls = 0
    orig_get_movie = MockTMDBClient.get_movie
    orig_get_show = MockTMDBClient.get_show

    async def tracked_get_movie(self: MockTMDBClient, tmdb_id: int) -> dict[str, Any]:
        nonlocal movie_calls
        movie_calls += 1
        return await orig_get_movie(self, tmdb_id)

    async def tracked_get_show(self: MockTMDBClient, tmdb_id: int) -> dict[str, Any]:
        nonlocal show_calls
        show_calls += 1
        return await orig_get_show(self, tmdb_id)

    monkeypatch.setattr(MockTMDBClient, "get_movie", tracked_get_movie)
    monkeypatch.setattr(MockTMDBClient, "get_show", tracked_get_show)

    # First detail fetch by TMDB ID imports movie on the fly (even unauthenticated)
    m_res1 = await client.get("/api/v1/catalog/tmdb/movies/278")
    assert m_res1.status_code == 200
    m1 = m_res1.json()
    assert m1["tmdb_id"] == 278
    assert m1["title"] == "The Shawshank Redemption"
    assert m1["id"] > 0
    assert movie_calls == 1

    # Second fetch finds it in DB -> zero extra TMDB get_movie calls
    m_res2 = await client.get("/api/v1/catalog/tmdb/movies/278")
    assert m_res2.status_code == 200
    assert m_res2.json()["id"] == m1["id"]
    assert movie_calls == 1

    # First detail fetch by TMDB ID imports show + seasons on the fly
    s_res1 = await client.get("/api/v1/catalog/tmdb/shows/1399")
    assert s_res1.status_code == 200
    s1 = s_res1.json()
    assert s1["tmdb_id"] == 1399
    assert s1["name"] == "Game of Thrones"
    assert len(s1["seasons"]) >= 1
    assert show_calls == 1

    # Second fetch finds show in DB -> zero extra TMDB get_show calls
    s_res2 = await client.get("/api/v1/catalog/tmdb/shows/1399")
    assert s_res2.status_code == 200
    assert s_res2.json()["id"] == s1["id"]
    assert show_calls == 1

    # Missing TMDB ID returns 404
    missing_res = await client.get("/api/v1/catalog/tmdb/movies/9999999")
    assert missing_res.status_code == 404


async def test_tmdb_client_singleflight_coalesces_concurrent_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    import httpx

    from app.services import tmdb_client as tc

    tc._response_cache.clear()
    tc._inflight_requests.clear()
    calls = 0

    class _FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"genres": [{"id": 28, "name": "Action"}]}

    class _FakeClient:
        is_closed = False

        async def get(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return _FakeResp()

    monkeypatch.setattr(tc, "_get_http_client", lambda _base: _FakeClient())
    client = tc.TMDBClient(api_key="test-key", base_url="https://mock.singleflight")
    r1, r2, r3 = await asyncio.gather(
        client.get_genres("movie"),
        client.get_genres("movie"),
        client.get_genres("movie"),
    )
    assert calls == 1
    assert r1 == r2 == r3
    assert isinstance(httpx.Limits(), httpx.Limits)
    tc._response_cache.clear()
    tc._inflight_requests.clear()


async def test_search_and_discover_include_watch_status_and_progress(
    client: AsyncClient,
) -> None:
    token, _ = await _register_and_login(client)
    headers = {"Authorization": f"Bearer {token}"}

    show_resp = await client.post("/api/v1/catalog/shows/1399/import", headers=headers)
    assert show_resp.status_code == 200
    show = show_resp.json()
    season1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]
    ep1 = season1["episodes"][0]

    # Watch 1 of 2 aired episodes -> 50% "watching" status in search & discover
    w1 = await client.post(f"/api/v1/tracking/episodes/{ep1['id']}/watch", headers=headers)
    assert w1.status_code == 200
    assert w1.json()["progress_percent"] == 50.0

    partial_search = await client.get(
        "/api/v1/catalog/search?q=Game&media_type=tv&page=1&limit=10",
        headers=headers,
    )
    assert partial_search.status_code == 200
    got_partial = [x for x in partial_search.json()["items"] if x["tmdb_id"] == 1399]
    assert len(got_partial) == 1
    assert got_partial[0]["watched"] is False
    assert got_partial[0]["episodes_watched"] == 1
    assert got_partial[0]["aired_episodes"] == 2
    assert got_partial[0]["progress_percent"] == 50.0
    assert got_partial[0]["watch_status"] == "watching"

    partial_discover = await client.get(
        "/api/v1/catalog/discover?media_type=tv&category=trending",
        headers=headers,
    )
    assert partial_discover.status_code == 200
    got_disc = [x for x in partial_discover.json()["items"] if x["tmdb_id"] == 1399]
    assert len(got_disc) == 1
    assert got_disc[0]["progress_percent"] == 50.0
    assert got_disc[0]["episodes_watched"] == 1
    assert got_disc[0]["aired_episodes"] == 2

    # Mark whole show watched -> 100% completed, then rewatch=true adds all aired episodes again
    w_all = await client.post(f"/api/v1/tracking/shows/{show['id']}/watch", headers=headers)
    assert w_all.status_code == 200
    assert w_all.json()["progress_percent"] == 100.0

    w_rewatch = await client.post(
        f"/api/v1/tracking/shows/{show['id']}/watch",
        headers=headers,
        json={"rewatch": True},
    )
    assert w_rewatch.status_code == 200
    assert w_rewatch.json()["added"] == 2
    assert w_rewatch.json()["progress_percent"] == 100.0

    completed_search = await client.get(
        "/api/v1/catalog/search?q=Game&media_type=tv&page=1&limit=10",
        headers=headers,
    )
    assert completed_search.status_code == 200
    got_done = [x for x in completed_search.json()["items"] if x["tmdb_id"] == 1399]
    assert got_done[0]["watched"] is True
    assert got_done[0]["episodes_watched"] == 2
    assert got_done[0]["aired_episodes"] == 2
    assert got_done[0]["progress_percent"] == 100.0
    assert got_done[0]["watch_status"] == "completed"

    # Movie watch & rewatch play counts reflected in search + discover
    movie_resp = await client.post("/api/v1/catalog/movies/278/import", headers=headers)
    assert movie_resp.status_code == 200
    movie = movie_resp.json()

    await client.post(f"/api/v1/tracking/movies/{movie['id']}/watch", headers=headers)
    await client.post(f"/api/v1/tracking/movies/{movie['id']}/watch", headers=headers)

    movie_search = await client.get(
        "/api/v1/catalog/search?q=Shawshank&media_type=movie&page=1&limit=10",
        headers=headers,
    )
    assert movie_search.status_code == 200
    shaw = [x for x in movie_search.json()["items"] if x["tmdb_id"] == 278]
    assert len(shaw) == 1
    assert shaw[0]["watched"] is True
    assert shaw[0]["plays"] == 2
    assert shaw[0]["progress_percent"] == 100.0
    assert shaw[0]["watch_status"] == "completed"

    movie_discover = await client.get(
        "/api/v1/catalog/discover?media_type=movie&category=trending",
        headers=headers,
    )
    assert movie_discover.status_code == 200
    shaw_disc = [x for x in movie_discover.json()["items"] if x["tmdb_id"] == 278]
    assert len(shaw_disc) == 1
    assert shaw_disc[0]["watched"] is True
    assert shaw_disc[0]["plays"] == 2
