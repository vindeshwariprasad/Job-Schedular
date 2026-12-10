from db.base import Base
from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.sql import func, text


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    name = Column(String(255), nullable=False)
    task_type = Column(String(50), nullable=False)  # api_call / script
    payload = Column(JSON, nullable=False)
    priority = Column(String(10), nullable=False, default="MEDIUM", server_default="MEDIUM")

    rate_limit_per_min = Column(Integer, default=60)
    is_active = Column(Boolean, default=True)
    webhook_url = Column(String(2048), nullable=True)

    # Idempotency-Key this job was created with (if any) and a hash of the
    # request body. Redis is the fast path; this makes "same key -> same job"
    # hold even if Redis lost the key (restart without persistence).
    idempotency_key = Column(String(256), nullable=True)
    idempotency_hash = Column(String(64), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # Cursor pagination of a user's jobs: WHERE user_id = ? AND id < ? ORDER BY id DESC
        Index("ix_jobs_user_id_id", "user_id", "id"),
        Index("uq_jobs_user_idempotency_key", "user_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL")),
    )
