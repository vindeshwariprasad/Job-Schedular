from auth import require_role
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, Request
from logging_config import get_logger
from pydantic import BaseModel
from services.audit_service import record_audit
from sqlalchemy.ext.asyncio import AsyncSession
from utils.client_ip import client_ip
from utils.feature_flags import FLAG_REGISTRY, get_all_flags, set_feature_flag

logger = get_logger("api.admin_features")

router = APIRouter(prefix="/admin/features", tags=["Admin Features"])


class FeatureToggle(BaseModel):
    enabled: bool


@router.get(
    "",
    summary="List feature flags",
)
async def list_features(
    current_user: User = Depends(require_role("ADMIN")),
):
    """Return current state of all feature flags."""
    return {"flags": get_all_flags()}


@router.patch(
    "/{flag_name}",
    summary="Toggle feature flag",
)
async def toggle_feature(
    flag_name: str,
    payload: FeatureToggle,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("ADMIN")),
):
    """Toggle a feature flag on or off."""
    if flag_name not in FLAG_REGISTRY:
        raise api_error(
            ErrorCode.UNKNOWN_FEATURE_FLAG,
            status_code=404,
            message=f"Unknown feature flag: {flag_name}",
        )

    old_value = set_feature_flag(flag_name, payload.enabled)
    old_display = old_value if old_value else str(FLAG_REGISTRY[flag_name]).lower()

    logger.warning(
        "Feature flag %s changed %s -> %s by user_id=%d",
        flag_name, old_display, str(payload.enabled).lower(), current_user.id,
    )

    record_audit(
        db,
        user_id=current_user.id,
        action="TOGGLE_FEATURE",
        resource_type="feature_flag",
        resource_id=flag_name,
        detail=f"Changed {flag_name}: {old_display} -> {str(payload.enabled).lower()}",
        ip_address=client_ip(request),
    )
    await db.commit()

    return {
        "flag": flag_name,
        "enabled": payload.enabled,
        "changed_by": current_user.id,
    }
