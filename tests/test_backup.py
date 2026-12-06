import io
import json
import zipfile

from httpx import AsyncClient


async def _register(client: AsyncClient, username: str = "backupuser") -> str:
    resp = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert resp.status_code == 201
    return resp.json()["access_token"]


async def test_tvtime_csv_and_zip_import_with_dedup(client: AsyncClient) -> None:
    token = await _register(client, "tvtime_u1")
    headers = {"Authorization": f"Bearer {token}"}

    movies_csv = (
        b"uuid,tvdb_id,imdb_id,title,year,created_at,watched_at,is_watched,rewatch_count\n"
        b"u1,3552,tt0092991,Evil Dead II,1987,2023-08-24T19:23:35Z,,false,0\n"
        b"u2,,tt0111161,The Shawshank Redemption,1994,"
        b"2024-01-01T10:00:00Z,2024-01-02T12:00:00Z,true,1\n"
    )

    episodes_csv = (
        b"series_tvdb_id,series_imdb_id,series_uuid,title,season,episode,"
        b"tvdb_id,is_watched,watched_at,rewatch_count,special\n"
        b"121361,,s1,Game of Thrones,1,1,3254641,true,2024-02-01 20:00:00,1,false\n"
        b"121361,,s1,Game of Thrones,1,2,3436411,false,,0,false\n"
    )

    resp = await client.post(
        "/api/v1/backup/import/tvtime?sync=true",
        headers=headers,
        files=[
            ("files", ("tvtime-movies.csv", movies_csv, "text/csv")),
            ("files", ("tvtime-series-episodes.csv", episodes_csv, "text/csv")),
        ],
        data={"skip_duplicates": "true"},
    )
    assert resp.status_code == 200
    job = resp.json()
    assert job["status"] == "completed"
    assert job["imported_movies"] == 2  # 1 watch + 1 rewatch
    assert job["watchlisted_movies"] == 1  # Evil Dead II
    assert job["imported_episodes"] == 2  # 1 watch + 1 rewatch
    assert job["not_found_count"] == 0

    # Re-importing same CSVs with skip_duplicates=true must not add duplicate plays
    resp_dup = await client.post(
        "/api/v1/backup/import/tvtime?sync=true",
        headers=headers,
        files=[
            ("files", ("tvtime-movies.csv", movies_csv, "text/csv")),
            ("files", ("tvtime-series-episodes.csv", episodes_csv, "text/csv")),
        ],
        data={"skip_duplicates": "true"},
    )
    assert resp_dup.status_code == 200
    dup_job = resp_dup.json()
    assert dup_job["imported_movies"] == 0
    assert dup_job["imported_episodes"] == 0
    assert dup_job["skipped_duplicates"] >= 3

    # Importing a ZIP containing TV Time CSVs into a second account works cleanly
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("tvtime-movies-2026-07-04.csv", movies_csv)
        zf.writestr("tvtime-series-episodes-2026-07-04.csv", episodes_csv)

    token2 = await _register(client, "tvtime_u2")
    headers2 = {"Authorization": f"Bearer {token2}"}
    reimp = await client.post(
        "/api/v1/backup/import/tvtime?sync=true",
        headers=headers2,
        files=[("files", ("tvtime-backup.zip", zip_buf.getvalue(), "application/zip"))],
    )
    assert reimp.status_code == 200
    r2 = reimp.json()
    assert r2["imported_movies"] == 2
    assert r2["watchlisted_movies"] == 1
    assert r2["imported_episodes"] == 2


async def test_json_backup_export_and_restore(client: AsyncClient) -> None:
    token1 = await _register(client, "json_u1")
    h1 = {"Authorization": f"Bearer {token1}"}

    m = (await client.post("/api/v1/catalog/movies/278/import", headers=h1)).json()
    await client.post(f"/api/v1/tracking/movies/{m['id']}/watch", headers=h1)
    await client.post(
        "/api/v1/tracking/ratings",
        headers=h1,
        json={"item_type": "movie", "item_id": m["id"], "rating": 9},
    )

    exp = await client.get("/api/v1/backup/export/json", headers=h1)
    assert exp.status_code == 200
    payload = json.loads(exp.content.decode("utf-8"))
    assert payload["format"] == "trackit-backup-v1"
    assert len(payload["history"]) == 1
    assert len(payload["ratings"]) == 1

    token2 = await _register(client, "json_u2")
    h2 = {"Authorization": f"Bearer {token2}"}
    imp = await client.post(
        "/api/v1/backup/import/json",
        headers=h2,
        files={"file": ("backup.json", exp.content, "application/json")},
    )
    assert imp.status_code == 200
    assert imp.json()["history"] == 1
    assert imp.json()["ratings"] == 1

    mm = await client.get("/api/v1/tracking/my-movies", headers=h2)
    assert mm.status_code == 200
    assert mm.json()["items"][0]["rating"] == 9
