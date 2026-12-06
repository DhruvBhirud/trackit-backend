from httpx import AsyncClient


async def _register_user(
    client: AsyncClient, username: str, email: str, display_name: str
) -> str:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": email,
            "password": "StrongPassword123!",
            "display_name": display_name,
        },
    )
    assert resp.status_code == 201
    return resp.json()["access_token"]


async def test_community_follow_profiles_and_feed(client: AsyncClient) -> None:
    alice_token = await _register_user(client, "alice", "alice@example.com", "Alice Viewer")
    bob_token = await _register_user(client, "bob", "bob@example.com", "Bob Streamer")
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}

    # Bob imports a show & movie, watches one episode and movie, and adds show to watchlist
    show = (await client.post("/api/v1/catalog/shows/1399/import", headers=bob_headers)).json()
    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=bob_headers)).json()
    movie2 = (await client.post("/api/v1/catalog/movies/766/import", headers=bob_headers)).json()

    season1 = [s for s in show["seasons"] if s["tmdb_season_number"] == 1][0]
    ep1 = season1["episodes"][0]
    await client.post(f"/api/v1/tracking/episodes/{ep1['id']}/watch", headers=bob_headers)
    await client.post(f"/api/v1/tracking/movies/{movie['id']}/watch", headers=bob_headers)
    await client.post(
        "/api/v1/tracking/watchlist",
        headers=bob_headers,
        json={"item_type": "movie", "item_id": movie2["id"]},
    )
    await client.post(
        "/api/v1/tracking/watchlist",
        headers=bob_headers,
        json={"item_type": "show", "item_id": show["id"]},
    )
    await client.post(
        "/api/v1/tracking/ratings",
        headers=bob_headers,
        json={"item_type": "movie", "item_id": movie["id"], "rating": 9},
    )

    # Alice searches community users and follows Bob
    search_res = await client.get("/api/v1/community/users?q=bob", headers=alice_headers)
    assert search_res.status_code == 200
    assert search_res.json()["total"] == 1
    assert search_res.json()["items"][0]["username"] == "bob"
    assert search_res.json()["items"][0]["is_following"] is False

    # Cannot follow self
    self_follow = await client.post("/api/v1/community/users/alice/follow", headers=alice_headers)
    assert self_follow.status_code == 400

    follow_res = await client.post("/api/v1/community/users/bob/follow", headers=alice_headers)
    assert follow_res.status_code == 200
    assert follow_res.json()["status"] == "accepted"
    assert follow_res.json()["following"] is True
    assert follow_res.json()["requested"] is False
    assert follow_res.json()["followers_count"] == 1

    # Bob receives a new_follower notification for his public profile, and sees Follow Back status
    bob_notifs = await client.get("/api/v1/community/notifications", headers=bob_headers)
    assert bob_notifs.status_code == 200
    assert bob_notifs.json()["unread_count"] == 1
    assert bob_notifs.json()["items"][0]["type"] == "new_follower"
    assert bob_notifs.json()["items"][0]["actor"]["username"] == "alice"
    assert bob_notifs.json()["items"][0]["actor"]["follows_you"] is True
    assert bob_notifs.json()["items"][0]["actor"]["is_following"] is False

    # Bob sees Alice in his followers list & follows_you flag on Alice profile
    followers_res = await client.get("/api/v1/community/users/bob/followers", headers=bob_headers)
    assert followers_res.status_code == 200
    assert followers_res.json()["total"] == 1
    assert followers_res.json()["items"][0]["username"] == "alice"

    alice_profile_for_bob = await client.get("/api/v1/community/users/alice", headers=bob_headers)
    assert alice_profile_for_bob.status_code == 200
    assert alice_profile_for_bob.json()["follows_you"] is True

    # Alice sees Bob's watched movies, tracked shows, and want-to-watch watchlist
    bob_movies = await client.get("/api/v1/community/users/bob/movies", headers=alice_headers)
    assert bob_movies.status_code == 200
    assert bob_movies.json()["total"] == 1
    assert bob_movies.json()["items"][0]["movie"]["title"] == "The Shawshank Redemption"
    assert bob_movies.json()["items"][0]["rating"] == 9

    bob_shows = await client.get("/api/v1/community/users/bob/shows", headers=alice_headers)
    assert bob_shows.status_code == 200
    assert bob_shows.json()["total"] == 1
    assert bob_shows.json()["items"][0]["show"]["name"] == "Game of Thrones"
    assert bob_shows.json()["items"][0]["progress_percent"] == 50.0

    bob_wl = await client.get("/api/v1/community/users/bob/watchlist", headers=alice_headers)
    assert bob_wl.status_code == 200
    assert bob_wl.json()["total"] == 2

    # Following feed shows Bob's watches & want-to-watch items
    feed_res = await client.get("/api/v1/community/feed", headers=alice_headers)
    assert feed_res.status_code == 200
    assert feed_res.json()["total"] == 4
    activity_types = {item["activity_type"] for item in feed_res.json()["items"]}
    assert activity_types == {
        "watched_movie",
        "watched_episode",
        "want_to_watch_movie",
        "want_to_watch_show",
    }

    # Unfollow Bob -> feed empties
    unfollow_res = await client.delete("/api/v1/community/users/bob/follow", headers=alice_headers)
    assert unfollow_res.status_code == 200
    assert unfollow_res.json()["following"] is False
    assert unfollow_res.json()["followers_count"] == 0

    empty_feed = await client.get("/api/v1/community/feed", headers=alice_headers)
    assert empty_feed.status_code == 200
    assert empty_feed.json()["total"] == 0


async def test_private_profile_follow_requests_and_follow_back(client: AsyncClient) -> None:
    alice_token = await _register_user(client, "alice_priv", "alicep@example.com", "Alice P")
    bob_token = await _register_user(client, "bob_priv", "bobp@example.com", "Bob P")
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}

    # Bob makes his account private and logs a movie
    patch_res = await client.patch(
        "/api/v1/auth/me", headers=bob_headers, json={"is_private": True}
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["is_private"] is True

    movie = (await client.post("/api/v1/catalog/movies/278/import", headers=bob_headers)).json()
    await client.post(f"/api/v1/tracking/movies/{movie['id']}/watch", headers=bob_headers)

    # Alice cannot view Bob's library before her request is accepted
    bob_summary = await client.get("/api/v1/community/users/bob_priv", headers=alice_headers)
    assert bob_summary.status_code == 200
    assert bob_summary.json()["is_private"] is True
    assert bob_summary.json()["can_view_library"] is False
    assert bob_summary.json()["movies_watched"] == 0  # hidden while private

    denied_movies = await client.get(
        "/api/v1/community/users/bob_priv/movies", headers=alice_headers
    )
    assert denied_movies.status_code == 403

    # Alice sends follow request -> pending, NOT yet following
    req_res = await client.post("/api/v1/community/users/bob_priv/follow", headers=alice_headers)
    assert req_res.status_code == 200
    assert req_res.json()["status"] == "pending"
    assert req_res.json()["requested"] is True
    assert req_res.json()["following"] is False
    assert req_res.json()["followers_count"] == 0

    # Still denied while pending
    still_denied = await client.get(
        "/api/v1/community/users/bob_priv/shows", headers=alice_headers
    )
    assert still_denied.status_code == 403

    # Bob does NOT get Follow Back yet because request isn't accepted; he sees follow_request
    bob_reqs = await client.get("/api/v1/community/follow-requests", headers=bob_headers)
    assert bob_reqs.status_code == 200
    assert bob_reqs.json()["total"] == 1
    assert bob_reqs.json()["items"][0]["username"] == "alice_priv"
    assert bob_reqs.json()["items"][0]["incoming_request_pending"] is True
    assert bob_reqs.json()["items"][0]["follows_you"] is False

    bob_notifs = await client.get("/api/v1/community/notifications", headers=bob_headers)
    assert bob_notifs.status_code == 200
    assert bob_notifs.json()["pending_requests_count"] == 1
    assert bob_notifs.json()["items"][0]["type"] == "follow_request"

    # Bob accepts Alice's request -> Alice gains access, Bob gets Follow Back option
    acc_res = await client.post(
        "/api/v1/community/follow-requests/alice_priv/accept", headers=bob_headers
    )
    assert acc_res.status_code == 200
    assert acc_res.json()["following"] is False  # Bob hasn't followed back yet

    alice_card_for_bob = await client.get(
        "/api/v1/community/users/alice_priv", headers=bob_headers
    )
    assert alice_card_for_bob.status_code == 200
    assert alice_card_for_bob.json()["follows_you"] is True
    assert alice_card_for_bob.json()["is_following"] is False

    # Alice now gets follow_request_accepted notification & can see Bob's movies
    alice_notifs = await client.get("/api/v1/community/notifications", headers=alice_headers)
    assert alice_notifs.status_code == 200
    assert alice_notifs.json()["items"][0]["type"] == "follow_request_accepted"

    allowed_movies = await client.get(
        "/api/v1/community/users/bob_priv/movies", headers=alice_headers
    )
    assert allowed_movies.status_code == 200
    assert allowed_movies.json()["total"] == 1

    # Bob follows Alice back -> accepted immediately (Alice is public)
    fb_res = await client.post("/api/v1/community/users/alice_priv/follow", headers=bob_headers)
    assert fb_res.status_code == 200
    assert fb_res.json()["following"] is True

    # Mark Bob notifications read
    read_res = await client.post("/api/v1/community/notifications/read", headers=bob_headers)
    assert read_res.status_code == 200
    assert read_res.json()["unread_count"] == 0

    # Bob removes Alice as a follower -> Alice loses access to Bob's private library
    rem_res = await client.delete(
        "/api/v1/community/followers/alice_priv", headers=bob_headers
    )
    assert rem_res.status_code == 200
    assert rem_res.json()["removed"] is True
    assert rem_res.json()["followers_count"] == 0

    denied_again = await client.get(
        "/api/v1/community/users/bob_priv/movies", headers=alice_headers
    )
    assert denied_again.status_code == 403
