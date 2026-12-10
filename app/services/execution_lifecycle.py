"""Shared execution state transitions used by the worker and the watchdog.

Dead-lettering is split in two so callers that process a *batch* of rows
under row locks (the watchdog) can commit once for the whole batch:

1. ``mark_dead_lettered``   - database writes only (status, events, DLQ row);
                              no commit.
2. ``announce_dead_lettered`` - side effects that must happen only after the
                              commit: Redis failed-queue push, live update,
                              metrics, webhook.

``move_to_dlq`` does both for the common single-execution case. Status, events
and the DLQ row are always written in ONE commit, so a crash can no longer
leave a FAILED execution without a DLQ row (which could never be replayed).
"""

from __future__ import annotations

import json

from constants import QUEUE_FAILED
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from logging_config import get_logger
from metrics.prometheus import job_dlq_total, job_failure_total
from redis import Redis
from services.event_service import emit_event_sync
from sqlalchemy.orm import Session

logger = get_logger("execution_lifecycle")

PUBSUB_CHANNEL = "execution:updates"


def queue_payload(execution: Execution) -> str:
    """Canonical queue message for an execution (same shape everywhere)."""
    return json.dumps({
        "execution_id": execution.execution_id,
        "job_id": execution.job_id,
        "trace_id": execution.trace_id,
    })


def publish_execution_update(redis: Redis, execution: Execution, job: Job) -> None:
    """Publish a status change for WebSocket clients. Never raises."""
    message = json.dumps({
        "execution_id": execution.execution_id,
        "job_id": execution.job_id,
        "user_id": job.user_id,
        "status": execution.status.value if hasattr(execution.status, "value") else str(execution.status),
        "attempt": execution.attempt,
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
        "error": execution.error,
        "trace_id": execution.trace_id,
    })
    try:
        redis.publish(PUBSUB_CHANNEL, message)
    except Exception as e:
        logger.error("Failed to publish execution update: %s", e)


def mark_dead_lettered(
    db: Session,
    redis: Redis | None,
    execution: Execution,
    *,
    error: str,
    reason: str,
    extra: dict | None = None,
) -> None:
    """Database part of dead-lettering. Does NOT commit."""
    execution.status = ExecutionStatus.FAILED
    execution.error = error
    # No live run any more: retire the lease. worker_id is kept as a record of
    # which worker ran it last (as it is for SUCCESS).
    execution.lease_token = None
    emit_event_sync(db, execution.execution_id, "FAILED",
                    {"error": error, "attempt": execution.attempt, "reason": reason}, redis)
    # `reason` is authoritative: extra details must never overwrite it.
    emit_event_sync(db, execution.execution_id, "DLQ", {**(extra or {}), "reason": reason}, redis)
    db.add(DeadLetterJob(
        job_id=execution.job_id,
        execution_id=execution.execution_id,
        payload={"job_id": execution.job_id, "execution_id": execution.execution_id},
        error=error,
    ))


def announce_dead_lettered(db: Session, redis: Redis, execution: Execution, job: Job, *, reason: str) -> None:
    """Side effects of dead-lettering, after the commit. Never raises."""
    try:
        redis.lpush(QUEUE_FAILED, execution.execution_id)
    except Exception as e:
        logger.error("Could not push %s to the failed queue: %s", execution.execution_id, e)
    publish_execution_update(redis, execution, job)
    job_failure_total.inc()
    job_dlq_total.inc()
    logger.warning(
        "Execution moved to DLQ (%s) after %d attempt(s): %s",
        reason, execution.attempt, execution.error,
        extra={"execution_id": execution.execution_id, "job_id": execution.job_id, "trace_id": execution.trace_id},
    )
    # Webhook (every DLQ path notifies; previously the circuit-open path didn't).
    try:
        from services.webhook_service import create_webhook_delivery

        create_webhook_delivery(db, job, execution)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error("Webhook creation error: %s", e, extra={"execution_id": execution.execution_id})


def move_to_dlq(
    db: Session,
    redis: Redis,
    execution: Execution,
    job: Job,
    *,
    error: str,
    reason: str,
    extra: dict | None = None,
) -> None:
    """Dead-letter one execution: one atomic commit, then side effects."""
    mark_dead_lettered(db, redis, execution, error=error, reason=reason, extra=extra)
    db.commit()
    announce_dead_lettered(db, redis, execution, job, reason=reason)
