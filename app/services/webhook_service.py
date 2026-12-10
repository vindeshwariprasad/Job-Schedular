"""Webhook delivery service — at-least-once delivery with exponential backoff."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from config import (
    WEBHOOK_MAX_AGE_HOURS,
    WEBHOOK_MAX_RETRIES,
    WEBHOOK_RATE_LIMIT_PER_MIN,
    WEBHOOK_TIMEOUT,
)
from db.models.execution import Execution
from db.models.job import Job
from db.models.webhook_delivery import WebhookDelivery, WebhookStatus
from logging_config import get_logger
from queues.rate_limiter import is_rate_limited
from services.event_service import emit_event_sync
from sqlalchemy.orm import Session
from utils.outbound import BlockedDestinationError, safe_request
from utils.results import serialize_result
from worker.circuit_breaker import CircuitBreaker, CircuitOpenError

logger = get_logger("webhook_service")


# Backoff schedule: attempt -> delay in seconds
_BACKOFF_DELAYS = {1: 0, 2: 60, 3: 120, 4: 240, 5: 480}


def create_webhook_delivery(
    db: Session,
    job: Job,
    execution: Execution,
    result_data: dict | None = None,
) -> None:
    """Create a webhook delivery record for a terminal execution.

    Called by the worker after SUCCESS or DLQ. Only adds the row to the
    session — the caller's ``db.commit()`` persists it atomically with
    the execution status update.

    Never raises — all errors are caught and logged.
    """
    try:
        if not job.webhook_url:
            return

        payload = json.dumps({
            "event": "execution.completed",
            "execution_id": execution.execution_id,
            "job_id": execution.job_id,
            "job_name": job.name,
            "status": execution.status.value if hasattr(execution.status, "value") else str(execution.status),
            "attempt": execution.attempt,
            "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
            "error": execution.error,
            "result": serialize_result(result_data),
        })

        delivery = WebhookDelivery(
            job_id=job.id,
            execution_id=execution.execution_id,
            webhook_url=job.webhook_url,
            payload=payload,
            status=WebhookStatus.PENDING,
            attempt=0,
            max_attempts=WEBHOOK_MAX_RETRIES,
            next_attempt_at=datetime.now(UTC),
        )
        db.add(delivery)
    except Exception as e:
        logger.error("Failed to create webhook delivery: %s", e)


def deliver_pending_webhooks(db: Session, redis, batch_size: int = 50) -> int:
    """Poll and deliver pending webhook deliveries.

    Called by the scheduler loop (leader only). Uses FOR UPDATE SKIP LOCKED
    to prevent double-delivery under concurrent schedulers.

    Returns the number of deliveries processed.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=WEBHOOK_MAX_AGE_HOURS)

    deliveries = (
        db.query(WebhookDelivery)
        .filter(
            WebhookDelivery.status.in_([WebhookStatus.PENDING, WebhookStatus.RETRY]),
            WebhookDelivery.next_attempt_at <= now,
        )
        .with_for_update(skip_locked=True)
        .limit(batch_size)
        .all()
    )

    processed = 0
    for delivery in deliveries:
        try:
            _process_single_delivery(db, redis, delivery, now, cutoff)
            processed += 1
        except Exception as e:
            logger.error(
                "Webhook delivery error for id=%d: %s",
                delivery.id, e,
            )
            db.rollback()

    return processed


def _process_single_delivery(
    db: Session,
    redis,
    delivery: WebhookDelivery,
    now: datetime,
    cutoff: datetime,
) -> None:
    """Process a single webhook delivery attempt."""
    # 6-hour cutoff check
    created = delivery.created_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if created and created < cutoff:
        delivery.status = WebhookStatus.FAILED
        delivery.last_error = "Exceeded maximum age"
        emit_event_sync(
            db, delivery.execution_id, "WEBHOOK_FAILED",
            {"reason": "max_age_exceeded", "delivery_id": delivery.id},
            redis,
        )
        db.commit()
        logger.warning("Webhook delivery %d expired (max age)", delivery.id)
        return

    # Per-domain rate limit
    domain = urlparse(delivery.webhook_url).netloc
    try:
        if is_rate_limited(redis, f"webhook:{domain}", WEBHOOK_RATE_LIMIT_PER_MIN, 60):
            logger.debug("Webhook rate-limited for domain %s", domain)
            return  # Will be picked up next cycle
    except Exception as e:
        logger.warning("Rate limit check failed for webhook: %s", e)
        return  # Skip this cycle, retry later

    # Circuit breaker check
    try:
        cb = CircuitBreaker(f"webhook:{domain}", redis)
        cb.check()
    except CircuitOpenError:
        logger.debug("Circuit open for webhook domain %s", domain)
        return  # Skip, retry later
    except Exception as e:
        logger.warning("Circuit breaker check failed for webhook: %s", e)
        return

    # HTTP POST
    delivery.attempt += 1
    try:
        response = safe_request(
            "POST", delivery.webhook_url,
            source="webhook",
            timeout=WEBHOOK_TIMEOUT,
            content=delivery.payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "JobScheduler-Webhook/1.0",
            },
        )
        delivery.http_status_code = response.status_code

        if response.status_code < 400:
            # Success
            delivery.status = WebhookStatus.DELIVERED
            delivery.delivered_at = now
            delivery.last_error = None
            try:
                cb.record_success()
            except Exception:
                pass
            emit_event_sync(
                db, delivery.execution_id, "WEBHOOK_SENT",
                {"delivery_id": delivery.id, "status_code": response.status_code},
                redis,
            )
            db.commit()
            logger.info("Webhook delivered: id=%d, status=%d", delivery.id, response.status_code)
            return

        if response.status_code == 429 or response.status_code >= 500:
            # Retryable
            _schedule_retry_or_fail(db, redis, delivery, now, f"HTTP {response.status_code}")
            try:
                cb.record_failure()
            except Exception:
                pass
            return

        # 4xx (non-429) — non-retryable
        delivery.status = WebhookStatus.FAILED
        delivery.last_error = f"HTTP {response.status_code}"
        emit_event_sync(
            db, delivery.execution_id, "WEBHOOK_FAILED",
            {"delivery_id": delivery.id, "status_code": response.status_code, "reason": "client_error"},
            redis,
        )
        db.commit()
        logger.warning("Webhook failed (non-retryable): id=%d, status=%d", delivery.id, response.status_code)

    except BlockedDestinationError as e:
        # Private/internal destination: permanent, never retried.
        delivery.status = WebhookStatus.FAILED
        delivery.last_error = "blocked_destination"
        emit_event_sync(
            db, delivery.execution_id, "WEBHOOK_FAILED",
            {"delivery_id": delivery.id, "reason": "blocked_destination", "detail": e.reason},
            redis,
        )
        db.commit()
        logger.warning("Webhook delivery %d blocked: destination not allowed (%s)", delivery.id, e.reason)

    except (httpx.ConnectError, httpx.TimeoutException, OSError) as e:
        _schedule_retry_or_fail(db, redis, delivery, now, str(e))
        try:
            cb.record_failure()
        except Exception:
            pass


def _schedule_retry_or_fail(
    db: Session,
    redis,
    delivery: WebhookDelivery,
    now: datetime,
    error_msg: str,
) -> None:
    """Schedule a retry or mark as FAILED if retries exhausted."""
    delivery.last_error = error_msg

    if delivery.attempt >= delivery.max_attempts:
        delivery.status = WebhookStatus.FAILED
        emit_event_sync(
            db, delivery.execution_id, "WEBHOOK_FAILED",
            {"delivery_id": delivery.id, "reason": "max_retries_exhausted", "attempts": delivery.attempt},
            redis,
        )
        db.commit()
        logger.warning("Webhook exhausted retries: id=%d, attempts=%d", delivery.id, delivery.attempt)
        return

    delay_seconds = _BACKOFF_DELAYS.get(delivery.attempt, 480)
    delivery.status = WebhookStatus.RETRY
    delivery.next_attempt_at = now + timedelta(seconds=delay_seconds)
    db.commit()
    logger.info(
        "Webhook retry scheduled: id=%d, attempt=%d, next_at=%s",
        delivery.id, delivery.attempt, delivery.next_attempt_at,
    )


def cleanup_old_deliveries(db: Session, retention_days: int = 30) -> int:
    """Delete delivered webhook records older than retention_days.

    Returns the number of records deleted.
    """
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    count = (
        db.query(WebhookDelivery)
        .filter(
            WebhookDelivery.status == WebhookStatus.DELIVERED,
            WebhookDelivery.delivered_at < cutoff,
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return count
