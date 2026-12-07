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
