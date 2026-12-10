from db.base import Base
from sqlalchemy import JSON, Column, DateTime, Index, Integer, String
from sqlalchemy.sql import func


class DeadLetterJob(Base):
    __tablename__ = "dead_letter_jobs"

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer)
    execution_id = Column(String(36))

    payload = Column(JSON)
    error = Column(String)

    failed_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # Cursor pagination of the DLQ for a user's jobs
        Index("ix_dead_letter_jobs_job_id_id", "job_id", "id"),
        # Retention: find old entries, and check "is this execution in the DLQ?"
        Index("ix_dead_letter_jobs_failed_at", "failed_at"),
        Index("ix_dead_letter_jobs_execution_id", "execution_id"),
    )
