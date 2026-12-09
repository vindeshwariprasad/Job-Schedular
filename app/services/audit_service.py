"""Audit log service — append-only record of mutating API actions."""

from __future__ import annotations

from db.models.audit_log import AuditLog
from logging_config import get_logger

logger = get_logger("audit_service")


def record_audit(
    db,
    *,
    user_id: int,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    detail: str | None = None,
    ip_address: str | None = None,
) -> None:
    """Append an audit log entry.

    Never raises — all errors are caught and logged so audit failures
    don't break the calling endpoint.
    """
    try:
        entry = AuditLog(
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            detail=detail,
            ip_address=ip_address,
        )
        db.add(entry)
    except Exception as e:
        logger.error("Failed to record audit log: %s", e)
