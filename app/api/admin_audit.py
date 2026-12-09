"""Admin audit log endpoint — read-only access to the append-only audit trail."""

from auth import require_role
from db.models.audit_log import AuditLog
from db.models.user import User
from db.session import get_db
from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/admin/audit-log", tags=["Admin Audit"])


@router.get(
    "",
    summary="List audit logs",
)
async def list_audit_logs(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100),
    action: str | None = Query(None),
    user_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("ADMIN")),
):
    """Return paginated audit log entries, newest first.

    Optionally filter by action type or user_id.
    """
    filters = []
    if action:
        filters.append(AuditLog.action == action)
    if user_id is not None:
        filters.append(AuditLog.user_id == user_id)

    count_q = select(func.count(AuditLog.id))
    if filters:
        count_q = count_q.where(*filters)
    count_result = await db.execute(count_q)
    total = count_result.scalar() or 0

    query = (
        select(AuditLog)
        .order_by(AuditLog.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    if filters:
        query = query.where(*filters)

    result = await db.execute(query)
    items = result.scalars().all()

    return {
        "items": [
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
            for entry in items
        ],
        "total": total,
        "page": page,
        "size": size,
    }
