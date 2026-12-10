"""Append-only event sourcing table for execution state transitions."""

from enum import StrEnum

from db.base import Base
from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func


class EventType(StrEnum):
    CREATED = "CREATED"
    STARTED = "STARTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"
    RATE_LIMITED = "RATE_LIMITED"
    BLOCKED = "BLOCKED"
    DLQ = "DLQ"
    REPLAYED = "REPLAYED"
    RECOVERED = "RECOVERED"  # watchdog: worker stopped heartbeating, job re-queued
    WEBHOOK_SENT = "WEBHOOK_SENT"
    WEBHOOK_FAILED = "WEBHOOK_FAILED"


class ExecutionEvent(Base):
    __tablename__ = "execution_events"

    id = Column(Integer, primary_key=True)
    execution_id = Column(String(36), nullable=False, index=True)
    event_type = Column(String(30), nullable=False)
    metadata_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
