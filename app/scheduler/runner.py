import json
import os
import signal
import socket
import sys
import time
import uuid

from config import (
    BACKPRESSURE_CRITICAL_THRESHOLD,
    BACKPRESSURE_WARN_THRESHOLD,
    CANARY_INTERVAL_SECONDS,
    RETENTION_INTERVAL,
    WATCHDOG_INTERVAL,
    validate_heartbeat_config,
)
from constants import ALL_READY_QUEUES, QUEUE_READY_MEDIUM
from db.session import SessionLocal
from logging_config import get_logger
from metrics.prometheus import (
    delayed_promoted_total,
    scheduler_backpressure_active,
    scheduler_cycles_throttled_total,
    scheduler_is_leader,
    scheduler_loop_errors_total,
)
from queues.delay_queue import promote_due, seconds_until_next_due
from queues.redis_client import redis_client
from scheduler.retention import run_retention
from scheduler.scheduler import recover_orphaned_executions, run_scheduler_once
from scheduler.watchdog import recover_stale_running
from services.dependency_service import sweep_blocked_executions
from utils.canary_status import record_injected
from utils.feature_flags import is_feature_enabled

logger = get_logger("scheduler.runner")

MIN_SLEEP = 0.5
MAX_SLEEP = 10.0
BACKOFF_MULTIPLIER = 1.5
RECOVERY_INTERVAL = 30  # seconds

# Leader election constants
LEADER_KEY = "scheduler_leader"
LEADER_TTL = 30  # seconds
STANDBY_RETRY_INTERVAL = 5  # seconds

# host:pid plus a random suffix: in containers the pid is often 1 and the
# hostname can repeat after a restart, so host:pid alone could make a new
# process look like the previous lock holder.
INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

# Ownership-checked lock operations. Each runs atomically in Redis, so the
# check ("is this lock mine?") and the action can't be split by another
# instance acquiring the lock in between (the classic GET-then-SET/DEL race).
_LOCK_ACQUIRE_LUA = """-- jobsched:lock_acquire
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
  redis.call('EXPIRE', KEYS[1], ARGV[2])
  return 1
end
if not current then
  redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
  return 1
end
return 0
"""

_LOCK_RENEW_LUA = """-- jobsched:lock_renew
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_LOCK_RELEASE_LUA = """-- jobsched:lock_release
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

SHUTDOWN = False


def handle_shutdown(signum, frame):
    global SHUTDOWN
    logger.info("Shutdown signal received, finishing current cycle...")
    SHUTDOWN = True


signal.signal(signal.SIGINT, handle_shutdown)
if sys.platform != "win32":
    signal.signal(signal.SIGTERM, handle_shutdown)


def _lock_script(r, script: str) -> int:
    return int(r.register_script(script)(keys=[LEADER_KEY], args=[INSTANCE_ID, LEADER_TTL], client=r))


def _try_acquire_lock(redis=None):
    """Take the leader lock if it is free - or already ours. Returns True if leader.

    "Already ours" matters after a Redis outage: this instance stepped down
    because it couldn't renew, but its lock may still be in Redis; it can
    resume immediately instead of waiting out the TTL.
    """
    r = redis or redis_client
    return _lock_script(r, _LOCK_ACQUIRE_LUA) == 1


def _renew_lock(redis=None):
    """Extend the lock only if this instance still owns it. Returns True if still leader.

    (Previously SET ... XX, which only checked that *a* lock existed: if ours
    had expired and another instance had taken over, renewing overwrote its
    lock and both believed they were leader.)
    """
    r = redis or redis_client
    return _lock_script(r, _LOCK_RENEW_LUA) == 1


def _release_lock(redis=None):
    """Release the leader lock only if we still own it (atomic check-and-delete)."""
    r = redis or redis_client
    if _lock_script(r, _LOCK_RELEASE_LUA) == 1:
        logger.info("Leader lock released")


def _check_backpressure(redis, backpressure_was_active: bool) -> tuple[bool, float | None]:
    """Check queue depth and return (is_active, sleep_seconds_or_None).

    Returns (True, sleep_seconds) if backpressure should throttle this cycle.
    Returns (False, None) if the scheduler should proceed normally.
    Logs only on state transitions (entering/exiting backpressure).
    """
    total_depth = sum(redis.llen(q) for q in ALL_READY_QUEUES)

    if total_depth > BACKPRESSURE_CRITICAL_THRESHOLD:
        if not backpressure_was_active:
            logger.critical(
                "Backpressure CRITICAL: queue depth %d exceeds %d, throttling scheduler",
                total_depth, BACKPRESSURE_CRITICAL_THRESHOLD,
            )
        scheduler_backpressure_active.set(1)
        return True, 30

    if total_depth > BACKPRESSURE_WARN_THRESHOLD:
        if not backpressure_was_active:
            logger.warning(
                "Backpressure WARNING: queue depth %d exceeds %d, throttling scheduler",
                total_depth, BACKPRESSURE_WARN_THRESHOLD,
            )
        scheduler_backpressure_active.set(1)
        return True, 5

    if backpressure_was_active:
        logger.info("Backpressure lifted: queue depth %d", total_depth)
    scheduler_backpressure_active.set(0)
    return False, None


def _inject_canary(redis) -> None:
    """Inject a synthetic canary payload into the medium-priority queue.

    The canary is a lightweight payload with ``"type": "canary"`` that the
    worker detects and processes without touching the database. It measures
    end-to-end pipeline health (scheduler → queue → worker).
    """
    canary_id = str(uuid.uuid4())
    payload = json.dumps({
        "type": "canary",
        "canary_id": canary_id,
        "injected_at": time.time(),
    })
    try:
        redis.lpush(QUEUE_READY_MEDIUM, payload)
        record_injected(redis)  # lets /health notice a canary that is never processed
        logger.info("Canary injected", extra={"canary_id": canary_id})
    except Exception as e:
        logger.error("Failed to inject canary: %s", e)


def start_scheduler(redis=None):
    r = redis or redis_client
    validate_heartbeat_config()  # the watchdog's timeout must tolerate missed beats

    logger.info(
        "Scheduler instance %s starting, adaptive polling %0.1fs-%0.1fs",
        INSTANCE_ID, MIN_SLEEP, MAX_SLEEP,
    )

    while not SHUTDOWN:
        # --- Standby: try to acquire leadership ---
        try:
            acquired = _try_acquire_lock(r)
        except Exception as e:
            scheduler_loop_errors_total.labels(stage="acquire").inc()
            logger.error("Failed to acquire leader lock: %s", e)
            scheduler_is_leader.set(0)
            time.sleep(STANDBY_RETRY_INTERVAL)
            continue

        if not acquired:
            scheduler_is_leader.set(0)
            logger.debug("Not leader, standby for %ds", STANDBY_RETRY_INTERVAL)
            time.sleep(STANDBY_RETRY_INTERVAL)
            continue

        # --- Leader: run scheduler loop ---
        scheduler_is_leader.set(1)
        logger.info("Acquired leader lock, instance=%s", INSTANCE_ID)

        sleep_seconds = MIN_SLEEP
        last_recovery = time.monotonic()
        last_watchdog = 0.0  # run on the first cycle: catches jobs orphaned during a failover
        last_canary = 0.0  # inject on first cycle
        last_retention = time.monotonic()  # first pass one interval after becoming leader
        backpressure_active = False

        while not SHUTDOWN:
            # Renew lock at the start of every iteration.
            # If Redis errors we cannot prove we still hold the lock, so step
            # down rather than keep scheduling: another instance may take over
            # once the TTL expires, and two leaders would double-schedule jobs.
            # Standby then retries acquisition every STANDBY_RETRY_INTERVAL.
            try:
                still_leader = _renew_lock(r)
            except Exception as e:
                scheduler_loop_errors_total.labels(stage="renew").inc()
                logger.error("Could not renew leader lock (%s); stepping down to standby", e)
                scheduler_is_leader.set(0)
                break
            if not still_leader:
                logger.warning("Lost leader lock, returning to standby")
                scheduler_is_leader.set(0)
                break

            # --- Canary injection (BEFORE backpressure gate) ---
            now_mono = time.monotonic()
            if now_mono - last_canary >= CANARY_INTERVAL_SECONDS:
                if is_feature_enabled("CANARY_ENABLED", r):
                    _inject_canary(r)
                last_canary = now_mono

            # --- Backpressure gate: holds back NEW work only ---
            # Maintenance below (delayed retries, watchdog, orphan recovery,
            # BLOCKED sweep, webhooks) keeps running: it moves work that was
            # already accepted, and it matters most when the system is
            # overloaded (e.g. workers crashing is what grows the queue).
            throttle_sleep: float | None = None
            if is_feature_enabled("BACKPRESSURE_ENABLED", r):
                try:
                    bp_active, bp_sleep = _check_backpressure(r, backpressure_active)
                except Exception as e:
                    # Can't read queue depth: Redis is unhealthy, so enqueueing
                    # would fail too. Skip this cycle; the next lock renewal
                    # decides whether we remain leader.
                    scheduler_loop_errors_total.labels(stage="backpressure").inc()
                    logger.error("Backpressure check failed (%s); skipping cycle", e)
                    time.sleep(STANDBY_RETRY_INTERVAL)
                    continue
                backpressure_active = bp_active
                if bp_active:
                    throttle_sleep = bp_sleep
            elif backpressure_active:
                backpressure_active = False
                scheduler_backpressure_active.set(0)

            db = SessionLocal()
            cycle_ok = False
            try:
                if throttle_sleep is not None:
                    # Due schedules stay due; they are picked up once the queue drains.
                    scheduler_cycles_throttled_total.inc()
                    sleep_seconds = throttle_sleep
                else:
                    processed = run_scheduler_once(db)

                    # Adaptive backoff: busy -> poll fast, idle -> slow down
                    if processed > 0:
                        sleep_seconds = MIN_SLEEP
                    else:
                        sleep_seconds = min(sleep_seconds * BACKOFF_MULTIPLIER, MAX_SLEEP)

                # Delayed retries whose wait is over become runnable (atomic, Redis clock).
                promoted = promote_due(r)
                if promoted:
                    delayed_promoted_total.inc(promoted)
                    if throttle_sleep is None:
                        sleep_seconds = MIN_SLEEP  # work just became available

                now = time.monotonic()

                # Heartbeat watchdog: recover RUNNING jobs whose worker died
                if now - last_watchdog >= WATCHDOG_INTERVAL:
                    recover_stale_running(db, r)
                    last_watchdog = now

                # Periodic recovery + BLOCKED sweep + webhooks (leader only)
                if now - last_recovery >= RECOVERY_INTERVAL:
                    recover_orphaned_executions(db)
                    sweep_blocked_executions(db, r)
                    if is_feature_enabled("WEBHOOKS_ENABLED", r):
                        from services.webhook_service import (
                            cleanup_old_deliveries,
                            deliver_pending_webhooks,
                        )
                        deliver_pending_webhooks(db, r)
                        cleanup_old_deliveries(db)
                    last_recovery = now

                # Retention (hourly by default). Isolated: a failure here is
                # logged and retried next interval; it never fails the cycle.
                if now - last_retention >= RETENTION_INTERVAL:
                    last_retention = now
                    try:
                        run_retention(db)
                    except Exception as e:
                        db.rollback()
                        scheduler_loop_errors_total.labels(stage="retention").inc()
                        logger.error("Retention pass failed: %s", e, exc_info=True)
                cycle_ok = True

            except Exception as e:
                logger.error("Scheduler error: %s", e, exc_info=True)
                db.rollback()
                sleep_seconds = min(sleep_seconds * BACKOFF_MULTIPLIER, MAX_SLEEP)
            finally:
                db.close()

            if cycle_ok:
                # Idle backoff (or a backpressure pause) can be long; never
                # oversleep the next watchdog run, the next recovery/webhook
                # pass, or the next delayed retry falling due.
                now = time.monotonic()
                wake_in = min(
                    sleep_seconds,
                    last_watchdog + WATCHDOG_INTERVAL - now,
                    last_recovery + RECOVERY_INTERVAL - now,
                )
                try:
                    until_due = seconds_until_next_due(r)
                except Exception as e:  # Redis hiccup: just use the normal backoff
                    logger.debug("Could not read next delayed due time: %s", e)
                    until_due = None
                if until_due is not None:
                    wake_in = min(wake_in, until_due)
                time.sleep(max(MIN_SLEEP, wake_in))
            else:
                time.sleep(sleep_seconds)  # error backoff unchanged (no tight loop on DB outages)

    # Shutdown: release lock if we hold it. If Redis is unavailable the lock
    # simply expires after LEADER_TTL and a standby takes over.
    try:
        _release_lock(r)
    except Exception as e:
        scheduler_loop_errors_total.labels(stage="release").inc()
        logger.warning("Could not release leader lock on shutdown (%s); it will expire in %ds", e, LEADER_TTL)
    scheduler_is_leader.set(0)
    logger.info("Scheduler shut down cleanly")
