from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.deps import get_current_user
from app.models import User
from app.schemas import UserStatsOut
from app.services.tracking_service import compute_user_stats

router = APIRouter(prefix="/api/v1/stats", tags=["stats"])


@router.get("/me", response_model=UserStatsOut)
async def get_my_stats(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserStatsOut:
    data = await compute_user_stats(db, user.id)
    return UserStatsOut(**data)
