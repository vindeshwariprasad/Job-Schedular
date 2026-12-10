"""Admin audit log endpoint — read-only access to the append-only audit trail."""

from auth import require_role
from db.models.audit_log import AuditLog
from db.models.user import User
from db.session import get_db
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from utils.pagination import CursorParams, cursor_params, paginate

router = APIRouter(prefix="/admin/audit-log", tags=["Admin Audit"])


@router.get(
    "",
    summary="List audit logs",
)
async def list_audit_logs(
    page_params: CursorParams = Depends(cursor_params(default_size=50)),
    action: str | None = Query(None, max_length=50),
    user_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("ADMIN")),
):
    """Return audit log entries, newest first, using cursor pagination.

    Optionally filter by action type or user_id.
    """
    filters = []
    if action:
        filters.append(AuditLog.action == action)
    if user_id is not None:
        filters.append(AuditLog.user_id == user_id)

    page = await paginate(
        db, select(AuditLog).where(*filters), AuditLog.id, resource="audit-log", params=page_params,
    )

    return page.to_dict([
        {
            "id": entry.id,
            "user_id": entry.user_id,
            "action": entry.action,
            "resource_type": entry.resource_type,
            "resource_id": entry.resource_id,
            "detail": entry.detail,
            "ip_address": entry.ip_address,
            "created_at": entry.created_at.isoformat() if entry.created_at else None,
        }
        for entry in page.items
    ])
