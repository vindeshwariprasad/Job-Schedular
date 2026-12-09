from auth import require_role
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, Request
from logging_config import get_logger
from schemas.auth import RoleUpdate, UserResponse
from services.audit_service import record_audit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("api.admin_users")

router = APIRouter(prefix="/admin/users", tags=["Admin Users"])


@router.patch(
    "/{user_id}/role",
    response_model=UserResponse,
    summary="Update user role",
)
async def update_user_role(
    user_id: int,
    payload: RoleUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("ADMIN")),
):
    """Promote or demote a user. Only ADMIN can call this."""
    if current_user.id == user_id:
        raise api_error(ErrorCode.CANNOT_CHANGE_OWN_ROLE, status_code=400)

    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()

    if target is None:
        raise api_error(ErrorCode.USER_NOT_FOUND, status_code=404)

    old_role = target.role
    target.role = payload.role
    record_audit(
        db,
        user_id=current_user.id,
        action="CHANGE_USER_ROLE",
        resource_type="user",
        resource_id=str(user_id),
        detail=f"Changed user {user_id} role: {old_role} -> {payload.role}",
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(target)

    logger.warning(
        "User role changed: user_id=%d %s -> %s by admin_id=%d",
        user_id, old_role, payload.role, current_user.id,
    )

    return target
