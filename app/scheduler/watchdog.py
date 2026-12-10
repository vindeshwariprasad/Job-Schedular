"""Heartbeat watchdog: recover jobs whose worker died.

Runs on the scheduler leader every WATCHDOG_INTERVAL seconds. A RUNNING
execution whose ``heartbeat_at`` is older than HEARTBEAT_TIMEOUT belongs to a
worker that crashed, was OOM-killed, or lost the database. Such a job is:

* re-queued (status PENDING, ``RECOVERED`` event) if it still has retries
  left - a crash counts as one attempt, so
* dead-lettered once ``attempt`` exceeds the job's max retries; a job that
  keeps crashing its worker ("poison pill") ends up in the DLQ instead of
  taking workers down forever.

This replaces the old rule "RUNNING for longer than VISIBILITY_TIMEOUT
(30s)", which re-queued healthy jobs that were simply long (jobs may run up
to JOB_EXECUTION_TIMEOUT = 120s), so they ran twice.

Correctness notes:

* Time comes from the DATABASE clock, the same clock the worker uses to
  write heartbeats, so host clock skew can't cause false recoveries.
* Rows are claimed with ``FOR UPDATE SKIP LOCKED`` and each batch is handled
  in ONE transaction; Redis/webhook side effects happen only after the
  commit. Two watchdogs (e.g. during a leader handover) can't both recover
  the same row, and a crash mid-batch leaves nothing half-done.
* Rows from before the heartbeat deploy (``heartbeat_at`` NULL) fall back
  to ``started_at``, so a rolling deploy is safe.
* The lease is retired (``lease_token`` cleared): if the presumed-dead
  worker is actually alive, it can no longer record a result (fencing).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from config import HEARTBEAT_TIMEOUT, MAX_RETRIES
from constants import QUEUE_PROCESSING, queue_for_priority
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.retry_policy import RetryPolicy
from logging_config import get_logger
from metrics.prometheus import watchdog_recovered_total
from redis import Redis
from services.event_service import emit_event_sync
from services.execution_lifecycle import (
    announce_dead_lettered,
    mark_dead_lettered,
    publish_execution_update,
    queue_payload,
)
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

logger = get_logger("scheduler.watchdog")

BATCH_SIZE = 100
MAX_PER_RUN = 1000  # bound one run; the next run picks up the rest


def _db_now(db: Session) -> datetime:
    """Current time according to the database (tz-aware UTC)."""
    value = db.execute(select(func.now())).scalar()
    if isinstance(value, str):  # SQLite returns CURRENT_TIMESTAMP as text (UTC)
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _stale_running(db: Session, cutoff: datetime, limit: int) -> list[Execution]:
    stale = or_(
        Execution.heartbeat_at < cutoff,
        and_(Execution.heartbeat_at.is_(None), Execution.started_at < cutoff),
    )
    return (
        db.query(Execution)
        .filter(Execution.status == ExecutionStatus.RUNNING, stale)
        .order_by(Execution.id)
        .with_for_update(skip_locked=True)
        .limit(limit)
        .all()
    )


def _remove_from_processing(redis: Redis, execution_id: str) -> int:
    """Drop a dead worker's claim(s) for *execution_id* from the processing list.

    Matches by execution_id rather than the exact JSON string, so messages
    built by any code path (scheduler, replay, unblock, retry) are found.
    The processing list only holds in-flight claims, so the scan is small.
    """
    removed = 0
    for item in redis.lrange(QUEUE_PROCESSING, 0, -1):
        try:
            if json.loads(item).get("execution_id") != execution_id:
                continue
        except (ValueError, AttributeError):
            continue
        removed += redis.lrem(QUEUE_PROCESSING, 0, item)
    return removed


def recover_stale_running(db: Session, redis: Redis, timeout: float = HEARTBEAT_TIMEOUT) -> dict[str, int]:
    """Recover RUNNING executions with a stale heartbeat. Returns counts by outcome."""
    cutoff = _db_now(db) - timedelta(seconds=timeout)
    totals = {"requeued": 0, "dlq": 0}

    while (budget := MAX_PER_RUN - totals["requeued"] - totals["dlq"]) > 0:
        limit = min(BATCH_SIZE, budget)
        batch = _stale_running(db, cutoff, limit)
        if not batch:
            break

        job_ids = {e.job_id for e in batch}
        jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids)).all()}
        policies = {p.job_id: p for p in db.query(RetryPolicy).filter(RetryPolicy.job_id.in_(job_ids)).all()}

        requeue: list[Execution] = []
        dead: list[Execution] = []
        for ex in batch:
            previous_worker = ex.worker_id
            last_heartbeat = ex.heartbeat_at.isoformat() if ex.heartbeat_at else None
            ex.attempt += 1  # the crash counts as an attempt
            ex.worker_id = None
            ex.heartbeat_at = None
            ex.lease_token = None  # fence off the presumed-dead worker
            policy = policies.get(ex.job_id)
            max_retries = policy.max_retries if policy else MAX_RETRIES
            details = {"reason": "heartbeat_lost", "previous_worker": previous_worker,
                       "last_heartbeat": last_heartbeat, "attempt": ex.attempt}

            if ex.attempt > max_retries:
                mark_dead_lettered(
                    db, redis, ex,
                    error=f"Worker {previous_worker or 'unknown'} stopped heartbeating "
                          f"(attempt {ex.attempt} of {max_retries})",
                    reason="heartbeat_lost_retries_exhausted",
                    extra={**details, "max_retries": max_retries},
                )
                dead.append(ex)
            else:
                ex.status = ExecutionStatus.PENDING
                ex.error = f"Recovered: worker {previous_worker or 'unknown'} stopped heartbeating"
                emit_event_sync(db, ex.execution_id, "RECOVERED", details, redis)
                requeue.append(ex)

        db.commit()  # one transaction for the whole batch; locks released here

        # Side effects only after the commit succeeded.
        for ex in requeue:
            job = jobs.get(ex.job_id)
            payload = queue_payload(ex)
            try:
                # The dead worker's claim is still in the processing list.
                _remove_from_processing(redis, ex.execution_id)
                redis.lpush(queue_for_priority(job.priority if job else "MEDIUM"), payload)
            except Exception as e:
                # Row is PENDING; orphan recovery re-enqueues it later.
                logger.error("Could not re-enqueue recovered %s: %s", ex.execution_id, e)
            if job:
                publish_execution_update(redis, ex, job)
            watchdog_recovered_total.labels(outcome="requeued").inc()
            logger.warning("Recovered execution from a dead worker",
                           extra={"execution_id": ex.execution_id, "job_id": ex.job_id, "attempt": ex.attempt})
        for ex in dead:
            job = jobs.get(ex.job_id)
            if job:
                announce_dead_lettered(db, redis, ex, job, reason="heartbeat_lost_retries_exhausted")
            watchdog_recovered_total.labels(outcome="dlq").inc()

        totals["requeued"] += len(requeue)
        totals["dlq"] += len(dead)
        if len(batch) < limit:
            break  # nothing more is stale right now

    if totals["requeued"] or totals["dlq"]:
        logger.warning("Watchdog recovered %d execution(s), %d dead-lettered",
                       totals["requeued"], totals["dlq"])
    return totals
