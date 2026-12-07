from auth import require_role
from db.models.user import User
from fastapi import APIRouter, Depends, HTTPException
from logging_config import get_logger
from pydantic import BaseModel
from utils.feature_flags import FLAG_REGISTRY, get_all_flags, set_feature_flag

logger = get_logger("api.admin_features")

router = APIRouter(prefix="/admin/features", tags=["Admin Features"])


class FeatureToggle(BaseModel):
    enabled: bool


@router.get("")
async def list_features(
    current_user: User = Depends(require_role("ADMIN")),
):
    """Return current state of all feature flags."""
    return {"flags": get_all_flags()}


@router.patch("/{flag_name}")
async def toggle_feature(
    flag_name: str,
    payload: FeatureToggle,
    current_user: User = Depends(require_role("ADMIN")),
):
    """Toggle a feature flag on or off."""
    if flag_name not in FLAG_REGISTRY:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown feature flag: {flag_name}",
        )

    old_value = set_feature_flag(flag_name, payload.enabled)
    old_display = old_value if old_value else str(FLAG_REGISTRY[flag_name]).lower()

    logger.warning(
        "Feature flag %s changed %s -> %s by user_id=%d",
        flag_name, old_display, str(payload.enabled).lower(), current_user.id,
    )

    return {
        "flag": flag_name,
        "enabled": payload.enabled,
        "changed_by": current_user.id,
    }
