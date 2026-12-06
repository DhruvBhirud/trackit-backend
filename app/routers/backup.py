import json
from datetime import date
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import get_db
from app.deps import get_current_user, get_session_factory, get_tmdb_client
from app.models import User
from app.services.backup_service import (
    export_json_backup,
    extract_tvtime_csvs,
    get_job,
    import_json_backup,
    list_user_jobs,
    run_tvtime_import,
    start_tvtime_import_job,
)
from app.services.tmdb_client import TMDBClient

router = APIRouter(prefix="/api/v1/backup", tags=["backup"])


@router.post("/import/tvtime")
async def import_tvtime_backup(
    files: list[UploadFile] = File(...),
    skip_duplicates: bool = Form(default=True),
    sync: bool = Query(default=False),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    tmdb: TMDBClient = Depends(get_tmdb_client),
):
    uploads: list[tuple[str, bytes]] = []
    for f in files:
        content = await f.read()
        uploads.append((f.filename or "upload.csv", content))

    try:
        movie_rows, episode_rows = extract_tvtime_csvs(uploads)
    except (ValueError, Exception) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not movie_rows and not episode_rows:
        raise HTTPException(
            status_code=400, detail="No TV Time movie or episode rows found in uploaded files"
        )

    if sync:
        job = await run_tvtime_import(
            db,
            user_id=user.id,
            movie_rows=movie_rows,
            episode_rows=episode_rows,
            tmdb=tmdb,
            skip_duplicates=skip_duplicates,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=job.to_dict())

    job = start_tvtime_import_job(
        session_factory,
        user_id=user.id,
        movie_rows=movie_rows,
        episode_rows=episode_rows,
        tmdb=tmdb,
        skip_duplicates=skip_duplicates,
    )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=job.to_dict())


@router.get("/jobs")
async def list_backup_jobs(
    user: User = Depends(get_current_user),
) -> list[dict[str, Any]]:
    return [j.to_dict() for j in list_user_jobs(user.id)]


@router.get("/jobs/{job_id}")
async def get_backup_job(
    job_id: str,
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    job = get_job(job_id, user.id)
    if job is None:
        raise HTTPException(status_code=404, detail="Backup job not found")
    return job.to_dict()


@router.get("/export/json")
async def export_trackit_json(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    data = await export_json_backup(db, user.id)
    filename = f"trackit-backup-{date.today().isoformat()}.json"
    return Response(
        content=json.dumps(data, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/import/json")
async def import_trackit_json(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    tmdb: TMDBClient = Depends(get_tmdb_client),
) -> dict[str, int]:
    raw = await file.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
        return await import_json_backup(db, user_id=user.id, payload=payload, tmdb=tmdb)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
