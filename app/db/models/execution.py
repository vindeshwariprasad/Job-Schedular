from enum import StrEnum

from db.base import Base
from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.sql import func


class ExecutionStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"

    @classmethod
    def terminal_states(cls):
        return {cls.SUCCESS, cls.FAILED}


class Execution(Base):
    __tablename__ = "executions"

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=False)

    execution_id = Column(String(36), nullable=False)
    trace_id = Column(String(36), nullable=True, index=True)
    status = Column(String(20), nullable=False)  # pending, running, success, failed
    attempt = Column(Integer, default=1)

    schedule_delay_seconds = Column(Float, nullable=True)

    started_at = Column(DateTime(timezone=True))
    finished_at = Column(DateTime(timezone=True))
    error = Column(String)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("execution_id", name="uq_execution_execution_id"),
    )

