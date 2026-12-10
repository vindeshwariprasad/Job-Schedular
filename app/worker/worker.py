from __future__ import annotations

import json
import os
import random
import signal
import socket
import sys
import threading
import time
import types
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime

from config import (
    BASE_RETRY_DELAY,
    CANARY_FAILURE_THRESHOLD,
    CIRCUIT_COOLDOWN_SECONDS,
    CIRCUIT_MAX_OPEN_RETRIES,
    HEARTBEAT_INTERVAL,
    JOB_EXECUTION_TIMEOUT,
    MAX_RETRIES,
    MAX_WORKERS,
    RATE_LIMIT_WINDOW,
    WORKER_POLL_TIMEOUT,
    validate_heartbeat_config,
)
from constants import (
    CANARY_STATUS_KEY,
    QUEUE_FAILED,
    QUEUE_PROCESSING,
    QUEUE_READY_HIGH,
    QUEUE_READY_LOW,
    QUEUE_READY_MEDIUM,
)
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.retry_policy import RetryPolicy
from db.session import SessionLocal
from logging_config import get_logger
from metrics.prometheus import (
    canary_failure_total,
    canary_healthy,
    canary_latency_seconds,
    canary_success_total,
    job_execution_duration,
    job_executions_total,
    job_retry_total,
    job_success_total,
    queue_delayed_size,
    queue_failed_size,
    queue_processing_size,
    queue_ready_priority_size,
    queue_ready_size,
    running_executions,
    worker_loop_errors_total,
    worker_stale_results_total,
)
from queues.delay_queue import delayed_sizes, schedule_delayed
from queues.rate_limiter import is_rate_limited
from queues.redis_client import redis_client
from redis import Redis
from redis.exceptions import RedisError
from services.event_service import emit_event_sync
from services.execution_lifecycle import move_to_dlq, publish_execution_update, queue_payload
from sqlalchemy import func
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.orm import Session
from utils.outbound import BlockedDestinationError
from utils.results import serialize_result
from worker.circuit_breaker import CircuitOpenError
from worker.executor import execute_job
from worker.heartbeat import HeartbeatManager

logger = get_logger("worker")

PUBSUB_CHANNEL = "execution:updates"

# Unique per worker process (and per restart): recorded on every execution it
# runs, and used to scope heartbeats to rows this process actually owns.
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

# Set by worker_loop(); None when process_execution is called directly (tests,
# scripts), in which case heartbeating is simply skipped.
_heartbeat: HeartbeatManager | None = None


@contextmanager
def _heartbeating(execution_id: str):
    """Heartbeat *execution_id* for the duration of the block."""
    hb = _heartbeat
    if hb is not None:
        hb.register(execution_id)
    try:
        yield
    finally:
        if hb is not None:
            hb.unregister(execution_id)


# Publishing lives in services.execution_lifecycle (shared with the watchdog);
# kept under this name for existing callers.
_publish_update = publish_execution_update

# ----------------------------
# Canary processing (no DB)
# ----------------------------
def _process_canary(redis: Redis, payload: dict) -> None:
    """Process a synthetic canary payload. Updates Redis health status and Prometheus counters.

    No database rows are created or read. The canary validates that the
    scheduler → queue → worker pipeline is functioning end-to-end.
    """
    canary_id = payload.get("canary_id", "unknown")
    injected_at = payload.get("injected_at", 0)

    try:
        latency = time.time() - injected_at
        canary_latency_seconds.observe(latency)
        canary_success_total.inc()

        # Reset consecutive failures and mark healthy
        redis.hset(CANARY_STATUS_KEY, mapping={
            "consecutive_failures": "0",
            "last_success_at": str(time.time()),
        })
        canary_healthy.set(1)

        logger.info(
            "Canary succeeded, latency=%.3fs",
            latency,
            extra={"canary_id": canary_id},
        )
    except Exception as e:
        _record_canary_failure(redis, canary_id, e)


def _record_canary_failure(redis: Redis, canary_id: str, error: Exception) -> None:
    """Record a canary failure and flip the health gauge if threshold is breached."""
    canary_failure_total.inc()

    try:
        failures = redis.hincrby(CANARY_STATUS_KEY, "consecutive_failures", 1)
    except Exception:
        # If Redis itself is down, we can't track — just log
        logger.error("Canary failed and Redis unavailable for tracking: %s", error)
        return

    if failures >= CANARY_FAILURE_THRESHOLD:
        canary_healthy.set(0)
        logger.critical(
            "Canary UNHEALTHY: %d consecutive failures (threshold=%d)",
            failures, CANARY_FAILURE_THRESHOLD,
            extra={"canary_id": canary_id},
        )
    else:
        logger.warning(
            "Canary failed (%d/%d): %s",
            failures, CANARY_FAILURE_THRESHOLD, error,
            extra={"canary_id": canary_id},
        )


# ----------------------------
# Graceful shutdown
# ----------------------------
SHUTDOWN = False


def handle_shutdown(signum: int, frame: types.FrameType | None) -> None:
    global SHUTDOWN
    logger.info("Shutdown signal received")
    SHUTDOWN = True


signal.signal(signal.SIGINT, handle_shutdown)
if sys.platform != "win32":
    signal.signal(signal.SIGTERM, handle_shutdown)


# ----------------------------
# Queue metrics updater
# ----------------------------
def update_queue_metrics(redis: Redis) -> None:
    high = redis.llen(QUEUE_READY_HIGH)
    med = redis.llen(QUEUE_READY_MEDIUM)
    low = redis.llen(QUEUE_READY_LOW)

    queue_ready_size.set(high + med + low)
    queue_ready_priority_size.labels(priority="high").set(high)
    queue_ready_priority_size.labels(priority="medium").set(med)
    queue_ready_priority_size.labels(priority="low").set(low)

    queue_processing_size.set(redis.llen(QUEUE_PROCESSING))
    queue_failed_size.set(redis.llen(QUEUE_FAILED))
    queue_delayed_size.set(sum(delayed_sizes(redis).values()))


# ----------------------------
# Weighted priority queue selection
# ----------------------------
def _pick_queue_order() -> list[str]:
    """Return queue poll order based on weighted random selection.

    60% chance: HIGH first, then MEDIUM, then LOW
    30% chance: MEDIUM first, then HIGH, then LOW
    10% chance: LOW first, then HIGH, then MEDIUM
    """
    roll = random.random()
    if roll < 0.6:
        return [QUEUE_READY_HIGH, QUEUE_READY_MEDIUM, QUEUE_READY_LOW]
    elif roll < 0.9:
        return [QUEUE_READY_MEDIUM, QUEUE_READY_HIGH, QUEUE_READY_LOW]
    else:
        return [QUEUE_READY_LOW, QUEUE_READY_HIGH, QUEUE_READY_MEDIUM]


# ----------------------------
# Thread-safe job handler
# ----------------------------
def handle_task(task: str | bytes) -> None:
    """Process a single task in its own thread with its own DB session."""
    if isinstance(task, bytes):
        task = task.decode("utf-8")

    payload = json.loads(task)

    # --- Canary detection: skip DB entirely ---
    if payload.get("type") == "canary":
        try:
            _process_canary(redis_client, payload)
        except Exception as e:
            canary_id = payload.get("canary_id", "unknown")
            _record_canary_failure(redis_client, canary_id, e)
        finally:
            redis_client.lrem(QUEUE_PROCESSING, 1, task)
        return

    # --- Normal job execution ---
    db = SessionLocal()
    try:
        execution_id: str = payload["execution_id"]
        trace_id: str | None = payload.get("trace_id")

        try:
            process_execution(db, redis_client, execution_id, trace_id=trace_id)
            _db_backoff.success()
        except Exception as e:
            if _is_db_connection_error(e):
                _db_backoff.failure()  # pauses claiming in worker_loop
            logger.error(
                "Worker error: %s", e,
                extra={"execution_id": execution_id, "trace_id": trace_id},
            )
            # Push back to medium queue as safe default (no DB lookup on error path)
            redis_client.lpush(QUEUE_READY_MEDIUM, task)
        finally:
            # Always remove from processing queue (either succeeded or re-enqueued)
            redis_client.lrem(QUEUE_PROCESSING, 1, task)
    finally:
        db.close()


# ----------------------------
# Worker main loop
# ----------------------------
# Idle polling: start fast so a job arriving shortly after the previous one
# is picked up quickly, then back off to WORKER_POLL_TIMEOUT to keep Redis
# load negligible when the system is quiet.
IDLE_POLL_MIN = 0.1
# Redis outage: back off exponentially up to this cap instead of crashing.
REDIS_BACKOFF_MIN = 1.0
REDIS_BACKOFF_MAX = 30.0


class _DatabaseBackoff:
    """Pause claiming while the database is unreachable.

    Without this, a database outage made the worker claim a job, fail to
    reach Postgres, push it back and claim it again: ~7-10 error lines per
    second, nothing gained. Connection errors back off exponentially
    (1 s -> 30 s, like Redis errors); the first success resets it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._delay = 0.0
        self._until = 0.0

    def failure(self) -> float:
        with self._lock:
            first = self._delay == 0
            self._delay = min(max(self._delay * 2, REDIS_BACKOFF_MIN), REDIS_BACKOFF_MAX)
            self._until = time.monotonic() + self._delay
            delay = self._delay
        worker_loop_errors_total.labels(kind="database").inc()
        if first:
            logger.error("Database unreachable; pausing job claims (backing off up to %.0fs)", REDIS_BACKOFF_MAX)
        return delay

    def success(self) -> None:
        with self._lock:
            if self._delay:
                logger.info("Database reachable again; resuming job claims")
            self._delay = 0.0
            self._until = 0.0

    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._until - time.monotonic())


_db_backoff = _DatabaseBackoff()


def _is_db_connection_error(exc: BaseException) -> bool:
    """Connection-level database failures (not a job's own errors)."""
    if isinstance(exc, OperationalError | InterfaceError | DisconnectionError):
        return True
    return isinstance(exc, DBAPIError) and bool(exc.connection_invalidated)


def _claim_next_task(redis: Redis) -> str | None:
    """Claim one task without blocking.

    Tries the ready queues in weighted priority order and atomically moves
    the first available task into the processing list (RPOPLPUSH), so a
    crash after claiming never loses it. Returns None if every queue is empty.

    Must not block: BRPOPLPUSH with timeout=0 waits *forever* on one queue,
    starving the other priorities, and with redis-py's socket timeout it
    raises after a few seconds and killed the worker process.
    """
    for queue in _pick_queue_order():
        task = redis.rpoplpush(queue, QUEUE_PROCESSING)
        if task:
            return task
    return None


def _sleep_unless_shutdown(seconds: float) -> None:
    """Sleep in short slices so SIGTERM is honoured promptly during backoff."""
    deadline = time.monotonic() + seconds
    while not SHUTDOWN:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.1))


def worker_loop(redis: Redis) -> None:
    global _heartbeat
    validate_heartbeat_config()
    executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures: list[Future[None]] = []
    idle_sleep = IDLE_POLL_MIN
    error_backoff = 0.0

    _heartbeat = HeartbeatManager(WORKER_ID, HEARTBEAT_INTERVAL, SessionLocal)
    _heartbeat.start()
    logger.info("Worker %s started with %d concurrent threads", WORKER_ID, MAX_WORKERS)

    while not SHUTDOWN:
        # Clean up completed futures
        futures = [f for f in futures if not f.done()]

        # If all threads are busy, wait briefly before polling again
        if len(futures) >= MAX_WORKERS:
            time.sleep(0.1)
            continue

        # Database unreachable: don't claim jobs we can't run (see _DatabaseBackoff).
        if (wait := _db_backoff.remaining()) > 0:
            _sleep_unless_shutdown(wait)
            continue

        try:
            update_queue_metrics(redis)
            task = _claim_next_task(redis)
        except RedisError as e:
            error_backoff = min(max(error_backoff * 2, REDIS_BACKOFF_MIN), REDIS_BACKOFF_MAX)
            worker_loop_errors_total.labels(kind="redis").inc()
            logger.error("Redis unavailable in worker loop: %s; retrying in %.0fs", e, error_backoff)
            _sleep_unless_shutdown(error_backoff)
            continue
        except Exception:
            # Never let an unexpected error kill the worker process.
            error_backoff = min(max(error_backoff * 2, REDIS_BACKOFF_MIN), REDIS_BACKOFF_MAX)
            worker_loop_errors_total.labels(kind="unexpected").inc()
            logger.exception("Unexpected error in worker loop; retrying in %.0fs", error_backoff)
            _sleep_unless_shutdown(error_backoff)
            continue

        if error_backoff:
            logger.info("Worker loop recovered")
            error_backoff = 0.0

        if not task:
            _sleep_unless_shutdown(idle_sleep)
            idle_sleep = min(idle_sleep * 2, WORKER_POLL_TIMEOUT)
            continue

        idle_sleep = IDLE_POLL_MIN
        future = executor.submit(handle_task, task)
        futures.append(future)

    # Graceful shutdown: wait for in-flight tasks to finish. The heartbeat
    # keeps running until they do, so the watchdog never mistakes a job that
    # is finishing during shutdown for an orphan.
    logger.info("Waiting for in-flight tasks to complete...")
    executor.shutdown(wait=True)
    _heartbeat.stop()
    _heartbeat = None  # no stale manager left behind once the loop has ended
    logger.info("Worker shut down cleanly")


# ----------------------------
# Delayed re-queue
# ----------------------------
RATE_LIMIT_RETRY_MIN = 1.0
RATE_LIMIT_RETRY_MAX = 2.0


def _requeue_after(redis: Redis, execution: Execution, job: Job, delay: float, reason: str) -> None:
    """Make a PENDING execution runnable again after *delay* seconds.

    Called after the PENDING status is committed. If Redis is unavailable the
    job is not lost: orphan recovery re-enqueues PENDING rows that are in no
    queue. (Raising here would make handle_task re-push the message at once,
    skipping the delay.)
    """
    try:
        schedule_delayed(redis, job.priority, queue_payload(execution), delay)
    except Exception as e:
        logger.error(
            "Could not schedule %s for %s (orphan recovery will re-enqueue it): %s",
            reason, execution.execution_id, e,
            extra={"execution_id": execution.execution_id, "job_id": execution.job_id},
        )


# ----------------------------
# Lease fencing
# ----------------------------
def _owns_lease(db: Session, execution: Execution, lease: str) -> bool:
    """True if this run may still record its result.

    Re-reads the row with a row lock (FOR UPDATE), held until the caller's
    commit: the watchdog claims rows with SKIP LOCKED, so it cannot recover
    the job between this check and the result being written.
    """
    current = (
        db.query(Execution)
        .filter(Execution.id == execution.id)
        .with_for_update()
        .populate_existing()  # fresh values, not the copy loaded at job start
        .one_or_none()
    )
    return (
        current is not None
        and current.status == ExecutionStatus.RUNNING
        and current.lease_token == lease
    )


def _discard_stale_result(db: Session, execution: Execution, outcome: str) -> None:
    """Drop the outcome of a run that lost its lease (presumed dead and replaced)."""
    db.rollback()  # releases the row lock; nothing of this run is written
    worker_stale_results_total.labels(outcome=outcome).inc()
    running_executions.dec()
    logger.warning(
        "Discarding stale %s: this run lost its lease (the job was recovered and re-queued)",
        outcome,
        extra={"execution_id": execution.execution_id, "job_id": execution.job_id, "worker_id": WORKER_ID},
    )


# ----------------------------
# Execution processing
# ----------------------------
def process_execution(db: Session, redis: Redis, execution_id: str, trace_id: str | None = None) -> None:
    running_executions.inc()
    start_time = time.time()

    execution = (
        db.query(Execution)
        .filter(Execution.execution_id == execution_id)
        .with_for_update()
        .first()
    )

    if not execution:
        running_executions.dec()
        return

    # Fallback: if trace_id not in queue payload (old messages), read from DB
    if trace_id is None:
        trace_id = execution.trace_id

    log_ctx = {"execution_id": execution.execution_id, "job_id": execution.job_id, "trace_id": trace_id}

    if execution.status != ExecutionStatus.PENDING:
        logger.info(
            "Skipping execution, current_state=%s",
            execution.status,
            extra=log_ctx,
        )
        running_executions.dec()
        return

    job = db.query(Job).filter(Job.id == execution.job_id).first()
    if not job:
        running_executions.dec()
        raise RuntimeError("Job not found")

    # ----------------------------
    # Rate limiting (check before marking RUNNING)
    # ----------------------------
    if is_rate_limited(
        redis,
        key=f"job:{job.id}",
        limit=job.rate_limit_per_min,
        window_seconds=RATE_LIMIT_WINDOW,
    ):
        # Jittered short wait instead of an immediate re-push (which spun the
        # job through the queue as fast as workers could poll it).
        delay = random.uniform(RATE_LIMIT_RETRY_MIN, RATE_LIMIT_RETRY_MAX)
        execution.status = ExecutionStatus.PENDING
        emit_event_sync(db, execution.execution_id, "RATE_LIMITED",
                        {"job_id": job.id, "retry_in_seconds": round(delay, 2)}, redis)
        db.commit()

        _requeue_after(redis, execution, job, delay, reason="rate_limited")
        running_executions.dec()
        return

    # Mark RUNNING (only after rate-limit passes). Ownership + first
    # heartbeat are written in the same commit, so the watchdog never sees a
    # RUNNING row without an owner (heartbeat uses the DB clock).
    execution.status = ExecutionStatus.RUNNING
    execution.started_at = datetime.now(UTC)
    execution.worker_id = WORKER_ID
    execution.heartbeat_at = func.now()
    # Unique per run. Results may only be recorded while this token is still
    # the row's token (see _owns_lease): if the watchdog recovered the job
    # meanwhile, this run's outcome is stale and is discarded.
    lease = str(uuid.uuid4())
    execution.lease_token = lease
    emit_event_sync(db, execution.execution_id, "STARTED", {"job_id": job.id, "attempt": execution.attempt}, redis)
    db.commit()
    _publish_update(redis, execution, job)

    job_executions_total.inc()

    # ----------------------------
    # Retry policy (per job)
    # ----------------------------
    policy = (
        db.query(RetryPolicy)
        .filter(RetryPolicy.job_id == job.id)
        .first()
    )

    max_retries: int = policy.max_retries if policy else MAX_RETRIES
    base_delay: int = policy.base_delay_seconds if policy else BASE_RETRY_DELAY

    # ----------------------------
    # Execute job (with hard timeout)
    # ----------------------------
    timeout: int = job.payload.get("timeout", JOB_EXECUTION_TIMEOUT)
    try:
        result_container: dict[str, dict] = {}
        error_container: dict[str, Exception] = {}

        def _run() -> None:
            try:
                result_container["value"] = execute_job(job)
            except Exception as exc:
                error_container["value"] = exc

        thread = threading.Thread(target=_run, daemon=True)
        # Heartbeat only while the job actually runs: once the join returns
        # (finished or timed out) the job stops heartbeating, so a hung job
        # thread can't keep its row looking alive.
        with _heartbeating(execution.execution_id):
            thread.start()
            thread.join(timeout=timeout)

        if thread.is_alive():
            raise TimeoutError(
                f"Job execution exceeded {timeout}s timeout"
            )
        if "value" in error_container:
            raise error_container["value"]

    except Exception as e:
        handle_failure(
            db,
            redis,
            execution,
            job,
            e,
            max_retries,
            base_delay,
            lease=lease,
        )
        return

    # ----------------------------
    # SUCCESS (only if we still own the run)
    # ----------------------------
    if not _owns_lease(db, execution, lease):
        _discard_stale_result(db, execution, "success")
        return
    execution.status = ExecutionStatus.SUCCESS
    execution.finished_at = datetime.now(UTC)
    execution.result = serialize_result(result_container.get("value"))  # same commit as SUCCESS
    execution.lease_token = None  # run finished; retire the lease
    emit_event_sync(db, execution.execution_id, "SUCCEEDED", {"job_id": job.id, "duration": round(time.time() - start_time, 3)}, redis)
    db.commit()
    _publish_update(redis, execution, job)

    job_success_total.inc()
    job_execution_duration.observe(time.time() - start_time)
    running_executions.dec()

    # ----------------------------
    # Unblock dependent children
    # ----------------------------
    try:
        from services.dependency_service import unblock_children
        unblocked = unblock_children(db, redis, job.id)
        if unblocked > 0:
            logger.info(
                "Unblocked %d child execution(s) after job %d succeeded",
                unblocked, job.id,
                extra=log_ctx,
            )
    except Exception as e:
        logger.error(
            "Failed to unblock children after job %d succeeded: %s",
            job.id, e,
            extra=log_ctx,
        )

    # ----------------------------
    # Webhook delivery (SUCCESS)
    # ----------------------------
    try:
        from services.webhook_service import create_webhook_delivery
        create_webhook_delivery(db, job, execution, result_data=result_container.get("value"))
        db.commit()
    except Exception as e:
        logger.error("Webhook creation error: %s", e, extra=log_ctx)


# ----------------------------
# Failure handling + retry / DLQ
# ----------------------------
def handle_failure(
    db: Session,
    redis: Redis,
    execution: Execution,
    job: Job,
    error: Exception,
    max_retries: int,
    base_delay: int,
    lease: str | None = None,
) -> None:
    # Fencing: a run whose lease was lost must not retry, re-queue or
    # dead-letter the job - the watchdog already handed it to another run.
    # (lease is None only for direct calls that never took a lease.)
    if lease is not None and not _owns_lease(db, execution, lease):
        _discard_stale_result(db, execution, "failure")
        return

    execution.lease_token = None  # this run is over, whatever happens next

    # ----------------------------
    # Circuit breaker open — re-enqueue without consuming retry budget
    # ----------------------------
    if isinstance(error, CircuitOpenError):
        # Track how many times we've been blocked by an open circuit
        circuit_retries = 0
        if execution.error and "circuit_retries=" in execution.error:
            raw = execution.error.split("circuit_retries=")[1]
            # Strip trailing non-digit characters like ')'
            digits = "".join(c for c in raw if c.isdigit())
            circuit_retries = int(digits) if digits else 0
        circuit_retries += 1

        if circuit_retries > CIRCUIT_MAX_OPEN_RETRIES:
            # Exhausted circuit-open retries — send to DLQ
            execution.attempt += 1
            move_to_dlq(
                db, redis, execution, job,
                error=f"Circuit open for {error.endpoint} after {circuit_retries} attempts",
                reason="circuit_open_exhausted",
                extra={"circuit_retries": circuit_retries},
            )
            running_executions.dec()
            return

        # Re-enqueue without incrementing attempt, once the circuit may have
        # cooled down (an immediate re-push just hit the open circuit again).
        execution.error = f"Circuit open for {error.endpoint} (circuit_retries={circuit_retries})"
        execution.status = ExecutionStatus.PENDING
        emit_event_sync(db, execution.execution_id, "RETRYING",
                        {"reason": "circuit_open", "circuit_retry": circuit_retries,
                         "retry_in_seconds": CIRCUIT_COOLDOWN_SECONDS}, redis)
        db.commit()
        _publish_update(redis, execution, job)
        running_executions.dec()

        logger.info(
            "Circuit open, retrying in %ss (circuit_retry %d/%d)",
            CIRCUIT_COOLDOWN_SECONDS, circuit_retries, CIRCUIT_MAX_OPEN_RETRIES,
            extra={"execution_id": execution.execution_id, "job_id": execution.job_id, "trace_id": execution.trace_id},
        )
        _requeue_after(redis, execution, job, CIRCUIT_COOLDOWN_SECONDS, reason="circuit_open")
        return

    # Destination refused by the SSRF guard: permanent, retrying can't help.
    if isinstance(error, BlockedDestinationError):
        execution.attempt += 1
        move_to_dlq(
            db, redis, execution, job,
            error=str(error),
            reason="blocked_destination",
            extra={"block_reason": error.reason},
        )
        running_executions.dec()
        return

    execution.attempt += 1
    execution.error = str(error)

    # FINAL FAILURE -> DLQ
    if execution.attempt > max_retries:
        move_to_dlq(
            db, redis, execution, job,
            error=str(error),
            reason="max_retries_exhausted",
            extra={"max_retries": max_retries},
        )
        running_executions.dec()
        return

    # RETRY with exponential backoff, waiting in the delayed queue (the
    # worker thread is free immediately; the job is visible to orphan
    # recovery as "queued", so it is never run twice).
    delay = base_delay * (2 ** (execution.attempt - 1))
    logger.warning(
        "Execution failed (attempt %d/%d), retrying in %ss: %s",
        execution.attempt, max_retries, delay, str(error),
        extra={"execution_id": execution.execution_id, "job_id": execution.job_id, "trace_id": execution.trace_id},
    )
    execution.status = ExecutionStatus.PENDING
    emit_event_sync(db, execution.execution_id, "RETRYING",
                    {"error": str(error), "attempt": execution.attempt, "max_retries": max_retries,
                     "retry_in_seconds": delay}, redis)
    db.commit()
    _publish_update(redis, execution, job)

    job_retry_total.inc()
    running_executions.dec()
    _requeue_after(redis, execution, job, delay, reason="retry")
