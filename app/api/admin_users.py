from auth import require_role
from db.models.user import User
from db.session import get_db
from fastapi import APIRouter, Depends, HTTPException
from logging_config import get_logger
from schemas.auth import RoleUpdate, UserResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("api.admin_users")

router = APIRouter(prefix="/admin/users", tags=["Admin Users"])


@router.patch("/{user_id}/role", response_model=UserResponse)
async def update_user_role(
    user_id: int,
    payload: RoleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("ADMIN")),
):
    """Promote or demote a user. Only ADMIN can call this."""
    if current_user.id == user_id:
        raise HTTPException(
            status_code=400,
            detail="Cannot change your own role",
        )

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()

    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    old_role = target.role
    target.role = payload.role
    await db.commit()
    await db.refresh(target)

    logger.warning(
        "User role changed: user_id=%d %s -> %s by admin_id=%d",
        user_id, old_role, payload.role, current_user.id,
    )

    return target
