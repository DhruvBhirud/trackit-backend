import re
from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OAuthDeviceCode, utcnow


async def _setup_oauth_client_and_token(client: AsyncClient) -> dict[str, str]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "username": "traktuser",
            "email": "trakt@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201
    app_jwt = reg.json()["access_token"]

    app_res = await client.post(
        "/api/v1/auth/oauth-apps",
        headers={"Authorization": f"Bearer {app_jwt}"},
        json={
            "name": "PyTrakt Test",
            "redirect_uris": ["http://localhost:9999/callback"],
        },
    )
    assert app_res.status_code == 201
    client_id = app_res.json()["client_id"]
    client_secret = app_res.json()["client_secret"]

    # Consent approval -> auth code
    consent = await client.post(
        "/api/v1/auth/oauth-consent",
        headers={"Authorization": f"Bearer {app_jwt}"},
        json={
            "client_id": client_id,
            "redirect_uri": "http://localhost:9999/callback",
            "state": "xyz",
            "approved": True,
        },
    )
    assert consent.status_code == 200
    code = consent.json()["code"]

    tok = await client.post(
        "/oauth/token",
        json={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": "http://localhost:9999/callback",
            "grant_type": "authorization_code",
        },
    )
    assert tok.status_code == 200
    token_data = tok.json()
    assert token_data["token_type"] == "bearer"
    assert token_data["access_token"]
    assert token_data["refresh_token"]

    return {
        "app_jwt": app_jwt,
        "client_id": client_id,
        "client_secret": client_secret,
        "access_token": token_data["access_token"],
        "refresh_token": token_data["refresh_token"],
    }


async def test_trakt_headers_and_oauth_flows(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    creds = await _setup_oauth_client_and_token(client)

    # Missing/wrong version -> 400
    r_bad_ver = await client.get(
        "/users/settings",
        headers={"trakt-api-version": "1", "trakt-api-key": creds["client_id"]},
    )
    assert r_bad_ver.status_code == 400

    # Invalid api key -> 403
    r_bad_key = await client.get(
        "/users/settings",
        headers={"trakt-api-version": "2", "trakt-api-key": "wrong-key"},
    )
    assert r_bad_key.status_code == 403

    # Missing bearer -> 401
    r_no_auth = await client.get(
        "/users/settings",
        headers={"trakt-api-version": "2", "trakt-api-key": creds["client_id"]},
    )
    assert r_no_auth.status_code == 401

    # Valid call
    r_ok = await client.get(
        "/users/settings",
        headers={
            "trakt-api-version": "2",
            "trakt-api-key": creds["client_id"],
            "Authorization": f"Bearer {creds['access_token']}",
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["user"]["username"] == "traktuser"
    assert "X-Ratelimit" in r_ok.headers

    # Device flow
    dc = await client.post("/oauth/device/code", json={"client_id": creds["client_id"]})
    assert dc.status_code == 200
    dc_data = dc.json()
    assert dc_data["expires_in"] == 600
    assert dc_data["interval"] == 5

    # Pending -> 400
    poll1 = await client.post(
        "/oauth/device/token",
        json={
            "code": dc_data["device_code"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
    )
    assert poll1.status_code == 400

    # Polling immediately again -> 429
    poll_fast = await client.post(
        "/oauth/device/token",
        json={
            "code": dc_data["device_code"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
    )
    assert poll_fast.status_code == 429

    # Authorize device code and backdate last_polled_at so poll succeeds
    act = await client.post(
        "/api/v1/auth/device-activate",
        headers={"Authorization": f"Bearer {creds['app_jwt']}"},
        json={"user_code": dc_data["user_code"], "approved": True},
    )
    assert act.status_code == 200
    res = await db_session.execute(
        select(OAuthDeviceCode).where(OAuthDeviceCode.user_code == dc_data["user_code"])
    )
    dev_row = res.scalar_one()
    dev_row.last_polled_at = utcnow() - timedelta(seconds=10)
    await db_session.commit()

    poll_ok = await client.post(
        "/oauth/device/token",
        json={
            "code": dc_data["device_code"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
    )
    assert poll_ok.status_code == 200
    assert poll_ok.json()["access_token"]

    # Already used -> 409
    poll_used = await client.post(
        "/oauth/device/token",
        json={
            "code": dc_data["device_code"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
    )
    assert poll_used.status_code == 409

    # Refresh token & revoke
    refreshed = await client.post(
        "/oauth/token",
        json={
            "refresh_token": creds["refresh_token"],
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "grant_type": "refresh_token",
        },
    )
    assert refreshed.status_code == 200
    new_access = refreshed.json()["access_token"]

    rev = await client.post(
        "/oauth/revoke",
        json={
            "token": new_access,
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
    )
    assert rev.status_code == 200

    after_revoke = await client.get(
        "/users/settings",
        headers={
            "trakt-api-version": "2",
            "trakt-api-key": creds["client_id"],
            "Authorization": f"Bearer {new_access}",
        },
    )
    assert after_revoke.status_code == 401


async def test_trakt_sync_scrobble_and_progress(client: AsyncClient) -> None:
    creds = await _setup_oauth_client_and_token(client)
    headers = {
        "trakt-api-version": "2",
        "trakt-api-key": creds["client_id"],
        "Authorization": f"Bearer {creds['access_token']}",
    }

    # Search by imdb id triggers TMDB /find fallback & auto-import
    srch = await client.get("/search/imdb/tt0111161?type=movie", headers=headers)
    assert srch.status_code == 200
    assert srch.json()[0]["movie"]["ids"]["imdb"] == "tt0111161"

    # Sync history with movie + show season/episode selection + tvdb episode + unknown item
    sync_resp = await client.post(
        "/sync/history",
        headers=headers,
        json={
            "movies": [
                {
                    "watched_at": "2026-12-01T20:00:00.000Z",
                    "ids": {"imdb": "tt0111161"},
                },
                {"ids": {"imdb": "tt9999999"}},
            ],
            "shows": [
                {
                    "ids": {"tmdb": 1399},
                    "seasons": [
                        {
                            "number": 1,
                            "episodes": [
                                {
                                    "number": 1,
                                    "watched_at": "2026-12-02T21:00:00.000Z",
                                },
                            ],
                        }
                    ],
                }
            ],
            "episodes": [{"ids": {"tvdb": 3254641}}],
        },
    )
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["added"] == {"movies": 1, "episodes": 2}
    assert len(sync_data["not_found"]["movies"]) == 1

    # History GET + pagination headers + ISO millisecond timestamps
    hist_resp = await client.get("/sync/history?page=1&limit=2", headers=headers)
    assert hist_resp.status_code == 200
    assert hist_resp.headers["X-Pagination-Page"] == "1"
    assert hist_resp.headers["X-Pagination-Limit"] == "2"
    assert hist_resp.headers["X-Pagination-Item-Count"] == "3"
    assert hist_resp.headers["X-Pagination-Page-Count"] == "2"
    items = hist_resp.json()
    assert len(items) == 2
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$", items[0]["watched_at"])

    # Watched shows & movies
    wm = await client.get("/sync/watched/movies", headers=headers)
    assert wm.status_code == 200
    assert wm.json()[0]["plays"] == 1

    ws = await client.get("/sync/watched/shows", headers=headers)
    assert ws.status_code == 200
    assert ws.json()[0]["plays"] == 2  # ep 1 watched twice

    # Remove 1 play by history ID
    first_ep_history_id = [i["id"] for i in items if i["type"] == "episode"][0]
    rem = await client.post(
        "/sync/history/remove", headers=headers, json={"ids": [first_ep_history_id]}
    )
    assert rem.status_code == 200
    assert rem.json()["deleted"]["episodes"] == 1

    # Show watched progress -> 1 completed out of 2 aired
    prog = await client.get("/shows/game-of-thrones/progress/watched", headers=headers)
    assert prog.status_code == 200
    pdata = prog.json()
    assert pdata["aired"] == 2
    assert pdata["completed"] == 1
    assert pdata["next_episode"]["number"] == 2

    # Scrobble start -> pause (<80%) -> playback list -> stop (>=80%) -> duplicate stop 409
    st = await client.post(
        "/scrobble/start",
        headers=headers,
        json={
            "show": {"ids": {"tmdb": 1399}},
            "episode": {"season": 1, "number": 2},
            "progress": 5.0,
        },
    )
    assert st.status_code == 200
    assert st.json()["action"] == "start"

    stop_low = await client.post(
        "/scrobble/stop",
        headers=headers,
        json={
            "show": {"ids": {"tmdb": 1399}},
            "episode": {"season": 1, "number": 2},
            "progress": 42.5,
        },
    )
    assert stop_low.status_code == 201
    assert stop_low.json()["action"] == "pause"

    pb = await client.get("/sync/playback", headers=headers)
    assert pb.status_code == 200
    assert len(pb.json()) == 1

    stop_high = await client.post(
        "/scrobble/stop",
        headers=headers,
        json={
            "show": {"ids": {"tmdb": 1399}},
            "episode": {"season": 1, "number": 2},
            "progress": 95.0,
        },
    )
    assert stop_high.status_code == 201
    assert stop_high.json()["action"] == "scrobble"

    # Playback row was deleted upon scrobble
    pb_after = await client.get("/sync/playback", headers=headers)
    assert len(pb_after.json()) == 0

    # Duplicate scrobble stop -> 409
    stop_dup = await client.post(
        "/scrobble/stop",
        headers=headers,
        json={
            "show": {"ids": {"tmdb": 1399}},
            "episode": {"season": 1, "number": 2},
            "progress": 96.0,
        },
    )
    assert stop_dup.status_code == 409
    assert "watched_at" in stop_dup.json()
    assert "expires_at" in stop_dup.json()

    # Last activities populated
    act = await client.get("/sync/last_activities", headers=headers)
    assert act.status_code == 200
    assert act.json()["movies"]["watched_at"] is not None
    assert act.json()["episodes"]["watched_at"] is not None

    # Users/me/stats
    ustats = await client.get("/users/me/stats", headers=headers)
    assert ustats.status_code == 200
    assert ustats.json()["movies"]["plays"] == 1
    assert ustats.json()["episodes"]["plays"] == 2
