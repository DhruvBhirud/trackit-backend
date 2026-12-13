from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.deps import get_current_user
from app.models import User
from app.schemas import UserStatsOut, YearlyStatsOut
from app.services.stats_service import compute_rich_user_stats, compute_yearly_stats

router = APIRouter(prefix="/api/v1/stats", tags=["stats"])


@router.get("/me", response_model=UserStatsOut)
async def get_my_stats(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserStatsOut:
    return await compute_rich_user_stats(db, user.id)


@router.get("/me/year/{year}", response_model=YearlyStatsOut)
async def get_my_yearly_stats(
    year: int = Path(..., ge=1900, le=2100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> YearlyStatsOut:
    return await compute_yearly_stats(db, user.id, year)
