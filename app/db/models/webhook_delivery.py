"""Webhook delivery tracking for at-least-once delivery guarantee."""

from enum import StrEnum

from db.base import Base
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func


class WebhookStatus(StrEnum):
    PENDING = "PENDING"
    RETRY = "RETRY"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"

    id = Column(Integer, primary_key=True)
    job_id = Column(Integer, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    execution_id = Column(String(36), nullable=False, index=True)
    webhook_url = Column(String(2048), nullable=False)
    payload = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default=WebhookStatus.PENDING)
    attempt = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String, nullable=True)
    http_status_code = Column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_webhook_deliveries_pending", "status", "next_attempt_at"),
        # Cursor pagination per job; also serves lookups by job_id alone
        Index("ix_webhook_deliveries_job_id_id", "job_id", "id"),
    )
