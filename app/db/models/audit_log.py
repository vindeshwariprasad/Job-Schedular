"""Append-only audit log for tracking mutating API actions."""

from enum import StrEnum

from db.base import Base
from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func


class AuditAction(StrEnum):
    CREATE_JOB = "CREATE_JOB"
    DELETE_JOB = "DELETE_JOB"
    CREATE_SCHEDULE = "CREATE_SCHEDULE"
    PAUSE_SCHEDULE = "PAUSE_SCHEDULE"
    RESUME_SCHEDULE = "RESUME_SCHEDULE"
    DELETE_SCHEDULE = "DELETE_SCHEDULE"
    REPLAY_DLQ = "REPLAY_DLQ"
    TOGGLE_FEATURE = "TOGGLE_FEATURE"
    CHANGE_USER_ROLE = "CHANGE_USER_ROLE"


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    action = Column(String(50), nullable=False, index=True)
    resource_type = Column(String(50), nullable=False)
    resource_id = Column(String(100), nullable=True)
    detail = Column(Text, nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
