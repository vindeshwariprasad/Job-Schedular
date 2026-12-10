from enum import StrEnum

from db.base import Base
from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.sql import func, text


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

    # Liveness / ownership while RUNNING (all NULL otherwise):
    # worker_id    - which worker process is running it ("host:pid:random")
    # heartbeat_at - last proof of life, written with the DATABASE clock so
    #                clock skew between hosts can't make a job look dead
    # lease_token  - unique per run; a worker may only record a result while
    #                its token is still current (fencing against a worker
    #                that was presumed dead and replaced)
    worker_id = Column(String(100), nullable=True)
    heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    lease_token = Column(String(36), nullable=True)

    started_at = Column(DateTime(timezone=True))
    finished_at = Column(DateTime(timezone=True))
    error = Column(String)
    # What the job returned (SUCCESS only), bounded by RESULT_MAX_BYTES.
    result = Column(JSON, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("execution_id", name="uq_execution_execution_id"),
        # Cursor pagination per job (and the only index on job_id, used by joins/cascades)
        Index("ix_executions_job_id_id", "job_id", "id"),
        # Watchdog scan: RUNNING rows with a stale heartbeat. Partial, so it only
        # holds the handful of running jobs, not the whole history.
        Index(
            "ix_executions_running_heartbeat",
            "heartbeat_at",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        # Retention job: old terminal rows only (see scheduler/retention.py).
        Index(
            "ix_executions_finished_terminal",
            "finished_at",
            postgresql_where=text("status IN ('SUCCESS', 'FAILED')"),
        ),
        # Partial index for the BLOCKED execution sweep (created in add_job_dependencies migration)
        Index(
            "ix_executions_status_blocked",
            "status",
            postgresql_where=text("status = 'BLOCKED'"),
        ),
    )
