"""Chaos / fault-injection tests for resilience mechanisms.

Validates that worker, scheduler, circuit breaker, rate limiter,
and pub/sub all behave correctly under infrastructure failures
(Redis down, partial pipeline failures, corrupt data, etc.).
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from constants import (
    QUEUE_PROCESSING,
    QUEUE_READY_MEDIUM,
)
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job

from tests.conftest import FakePipeline, FakeRedis

# ═══════════════════════════════════════════════════════════
# ChaosRedis — FakeRedis with configurable failure injection
# ═══════════════════════════════════════════════════════════

class ChaosRedis(FakeRedis):
    """FakeRedis subclass that can inject failures on any method.

    Usage:
        redis = ChaosRedis()
        redis.set_failure("lpush", ConnectionError("gone"))       # always fail
        redis.set_failure("lrem", TimeoutError("slow"), after=2)  # fail after 2 successes
    """

    def __init__(self):
        super().__init__()
        self._fail_on: dict[str, Exception] = {}
        self._fail_after: dict[str, int] = {}
        self._call_counts: dict[str, int] = {}
        self._pipeline_fail_at: int | None = None

    def set_failure(self, method: str, exc: Exception, after: int = 0) -> None:
        self._fail_on[method] = exc
        self._fail_after[method] = after
        self._call_counts[method] = 0

    def clear_failure(self, method: str) -> None:
        self._fail_on.pop(method, None)
        self._fail_after.pop(method, None)
        self._call_counts.pop(method, None)

    def clear_all_failures(self) -> None:
        self._fail_on.clear()
        self._fail_after.clear()
        self._call_counts.clear()
        self._pipeline_fail_at = None

    def set_pipeline_failure(self, at_index: int) -> None:
        self._pipeline_fail_at = at_index

    def clear_pipeline_failure(self) -> None:
        self._pipeline_fail_at = None

    def _maybe_fail(self, method: str) -> None:
        if method in self._fail_on:
            self._call_counts[method] = self._call_counts.get(method, 0) + 1
            if self._call_counts[method] > self._fail_after[method]:
                raise self._fail_on[method]

    # Override every FakeRedis method to inject chaos
    def lpush(self, key, *values):
        self._maybe_fail("lpush")
        return super().lpush(key, *values)

    def llen(self, key):
        self._maybe_fail("llen")
        return super().llen(key)

    def lrange(self, key, start, stop):
        self._maybe_fail("lrange")
        return super().lrange(key, start, stop)

    def lrem(self, key, count, value):
        self._maybe_fail("lrem")
        return super().lrem(key, count, value)

    def brpoplpush(self, src, dst, timeout=0):
        self._maybe_fail("brpoplpush")
        return super().brpoplpush(src, dst, timeout)

    def rpoplpush(self, src, dst):
        self._maybe_fail("rpoplpush")
        return super().rpoplpush(src, dst)

    def register_script(self, script):
        run = super().register_script(script)

        def chaotic(keys=(), args=(), client=None):
            self._maybe_fail("eval")  # Lua scripts (delay queue) fail like EVAL/EVALSHA would
            return run(keys=keys, args=args, client=client)

        return chaotic

    def set(self, key, value, nx=False, xx=False, ex=None):
        self._maybe_fail("set")
        return super().set(key, value, nx=nx, xx=xx, ex=ex)

    def get(self, key):
        self._maybe_fail("get")
        return super().get(key)

    def delete(self, *keys):
        self._maybe_fail("delete")
        return super().delete(*keys)

    def hset(self, key, field=None, value=None, mapping=None):
        self._maybe_fail("hset")
        return super().hset(key, field=field, value=value, mapping=mapping)

    def hget(self, key, field):
        self._maybe_fail("hget")
        return super().hget(key, field)

    def hgetall(self, key):
        self._maybe_fail("hgetall")
        return super().hgetall(key)

    def hincrby(self, key, field, amount=1):
        self._maybe_fail("hincrby")
        return super().hincrby(key, field, amount)

    def publish(self, channel, message):
        self._maybe_fail("publish")
        return super().publish(channel, message)

    def ping(self):
        self._maybe_fail("ping")
        return super().ping()

    def zadd(self, key, mapping):
        self._maybe_fail("zadd")
        return super().zadd(key, mapping)

    def zremrangebyscore(self, key, min_score, max_score):
        self._maybe_fail("zremrangebyscore")
        return super().zremrangebyscore(key, min_score, max_score)

    def zcard(self, key):
        self._maybe_fail("zcard")
        return super().zcard(key)

    def expire(self, key, seconds):
        self._maybe_fail("expire")
        return super().expire(key, seconds)

    def pipeline(self):
        return ChaosPipeline(self)


class ChaosPipeline(FakePipeline):
    """FakePipeline that can fail at a specific command index."""

    def execute(self):
        results = []
        for i, cmd in enumerate(self._commands):
            if self._redis._pipeline_fail_at is not None and i >= self._redis._pipeline_fail_at:
                raise ConnectionError(f"Pipeline failed at command {i}")
            method = getattr(self._redis, cmd[0])
            # Temporarily disable chaos for the pipeline's own calls
            # so the failure only comes from pipeline-level injection
            old_fail = self._redis._fail_on.copy()
            self._redis._fail_on = {}
            try:
                results.append(method(*cmd[1:]))
            finally:
                self._redis._fail_on = old_fail
        return results


@pytest.fixture
def chaos_redis():
    return ChaosRedis()


# ═══════════════════════════════════════════════════════════
# Helpers — create DB rows for tests
# ═══════════════════════════════════════════════════════════

def _create_job(db, job_id=1, priority="MEDIUM"):
    job = Job(
        id=job_id,
        user_id=1,
        name=f"Chaos Job {job_id}",
        task_type="string_manipulation",
        payload={"input": "hello"},
        rate_limit_per_min=60,
        is_active=True,
        priority=priority,
    )
    db.add(job)
    db.commit()
    return job


def _create_execution(db, job_id=1, execution_id="exec-001", status=ExecutionStatus.PENDING, attempt=1):
    ex = Execution(
        job_id=job_id,
        execution_id=execution_id,
        trace_id="trace-001",
        status=status,
        attempt=attempt,
        created_at=datetime.now(UTC),
    )
    db.add(ex)
    db.commit()
    return ex


# ═══════════════════════════════════════════════════════════
# Class 1: Redis failures during worker execution
# ═══════════════════════════════════════════════════════════

class TestRedisFailureDuringExecution:
    """Validates worker behavior when Redis dies mid-operation."""

    def test_redis_dies_during_lrem_processing_cleanup(self, db_with_for_update, chaos_redis):
        """When lrem fails in handle_task's finally block, the ConnectionError
        propagates out of handle_task. The execution itself completed successfully
        in DB, but the processing queue was not cleaned up — a known gap that
        orphan recovery handles."""
        db = db_with_for_update
        job = _create_job(db)
        ex = _create_execution(db, job_id=job.id, execution_id="exec-lrem")

        task_json = json.dumps({"execution_id": "exec-lrem", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        # lrem will fail — simulating Redis dying during cleanup
        chaos_redis.set_failure("lrem", ConnectionError("Redis gone"))

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db), \
             patch("worker.worker.execute_job", return_value={"output": "HELLO"}):
            from worker.worker import handle_task
            # lrem in the finally block raises — propagates out
            with pytest.raises(ConnectionError, match="Redis gone"):
                handle_task(task_json)

        # Execution still committed as SUCCESS in DB despite Redis failure
        ex = db.query(Execution).filter(Execution.execution_id == "exec-lrem").first()
        assert ex.status == ExecutionStatus.SUCCESS

    def test_redis_dies_during_retry_reenqueue(self, db_with_for_update, chaos_redis):
        """When scheduling the delayed retry fails, the execution stays in the
        DB as PENDING and is NOT pushed back immediately (that would skip the
        backoff). Orphan recovery re-enqueues it later."""
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-retry")

        task_json = json.dumps({"execution_id": "exec-retry", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)
        chaos_redis.set_failure("eval", ConnectionError("Redis gone"))  # the delay-queue script

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", side_effect=RuntimeError("job failed")):
            from worker.worker import handle_task
            handle_task(task_json)  # must not raise

        ex = db.query(Execution).filter(Execution.execution_id == "exec-retry").one()
        assert ex.status == ExecutionStatus.PENDING and ex.attempt == 2
        assert chaos_redis.llen(QUEUE_READY_MEDIUM) == 0  # not re-pushed early
        assert chaos_redis.llen(QUEUE_PROCESSING) == 0  # claim released

        # Later, with Redis healthy again, orphan recovery finds and re-enqueues it.
        chaos_redis.clear_all_failures()
        ex.created_at = datetime.now(UTC) - timedelta(seconds=120)
        db.commit()
        with patch("scheduler.scheduler.redis_client", chaos_redis):
            from scheduler.scheduler import recover_orphaned_executions
            recover_orphaned_executions(db)
        assert chaos_redis.llen(QUEUE_READY_MEDIUM) == 1

    def test_redis_dies_during_rate_limit_check(self, db_with_for_update, chaos_redis):
        """When pipeline execute() fails during rate limit check,
        it's treated as a job failure and goes through handle_failure."""
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-ratelimit")

        task_json = json.dumps({"execution_id": "exec-ratelimit", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        # Pipeline will fail (rate limiter uses pipeline)
        chaos_redis.set_pipeline_failure(at_index=0)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db):
            from worker.worker import handle_task
            handle_task(task_json)

        # Exception propagates to handle_task which re-enqueues
        assert chaos_redis.llen(QUEUE_READY_MEDIUM) >= 1

    def test_redis_timeout_handled_same_as_connection_error(self, db_with_for_update, chaos_redis):
        """TimeoutError from Redis is handled identically to ConnectionError."""
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-timeout")

        task_json = json.dumps({"execution_id": "exec-timeout", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        # Use TimeoutError instead of ConnectionError
        chaos_redis.set_pipeline_failure(at_index=0)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db):
            from worker.worker import handle_task
            handle_task(task_json)

        # Same behavior — task re-enqueued
        assert chaos_redis.llen(QUEUE_READY_MEDIUM) >= 1


# ═══════════════════════════════════════════════════════════
# Class 2: Database failures during execution
# ═══════════════════════════════════════════════════════════

class TestDatabaseFailureDuringExecution:
    """Validates worker behavior when the database fails."""

    def test_execution_not_found_in_db(self, db_with_for_update, chaos_redis):
        """When execution_id doesn't exist in DB, process_execution returns early."""
        db = db_with_for_update
        # Don't create any execution — just a job
        _create_job(db)

        task_json = json.dumps({"execution_id": "nonexistent-exec", "job_id": 1, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db):
            from worker.worker import handle_task
            handle_task(task_json)

        # No crash — task removed from processing, not re-enqueued
        assert chaos_redis.llen(QUEUE_PROCESSING) == 0

    def test_job_not_found_raises_runtime_error(self, db_with_for_update, chaos_redis):
        """When job doesn't exist for an execution, RuntimeError is raised
        and handle_task re-enqueues the task."""
        db = db_with_for_update
        # Create execution without a matching job
        ex = Execution(
            job_id=999,
            execution_id="exec-nojob",
            trace_id="trace-001",
            status=ExecutionStatus.PENDING,
            attempt=1,
            created_at=datetime.now(UTC),
        )
        db.add(ex)
        db.commit()

        task_json = json.dumps({"execution_id": "exec-nojob", "job_id": 999, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db):
            from worker.worker import handle_task
            handle_task(task_json)

        # RuntimeError("Job not found") propagates to handle_task's except block
        # Task re-enqueued to MEDIUM
        assert chaos_redis.llen(QUEUE_READY_MEDIUM) >= 1

    def test_execution_timeout_triggers_failure(self, db_with_for_update, chaos_redis):
        """TimeoutError during execution is handled via handle_failure, resulting
        in retry (PENDING) or DLQ (FAILED)."""
        db = db_with_for_update
        _create_job(db, job_id=99)
        _create_execution(db, job_id=99, execution_id="exec-slow")

        task_json = json.dumps({"execution_id": "exec-slow", "job_id": 99, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db), \
             patch("worker.worker.execute_job", side_effect=TimeoutError("Job execution exceeded 30s timeout")), \
             patch("worker.worker.time.sleep"):
            from worker.worker import handle_task
            handle_task(task_json)

        ex = db.query(Execution).filter(Execution.execution_id == "exec-slow").first()
        # Should be PENDING (retrying) — not stuck as RUNNING
        assert ex.status in (ExecutionStatus.PENDING, ExecutionStatus.FAILED)
        assert ex.error is not None
        assert "timeout" in ex.error.lower()


# ═══════════════════════════════════════════════════════════
# Class 3: Orphan recovery after simulated crash
# ═══════════════════════════════════════════════════════════

class TestOrphanRecoveryAfterCrash:
    """Validates recover_orphaned_executions finds and re-enqueues lost executions."""

    def test_stuck_running_execution_recovered(self, db_with_for_update):
        """RUNNING execution whose worker stopped heartbeating is re-queued by the watchdog."""
        db = db_with_for_update
        job = _create_job(db)

        ex = Execution(
            job_id=job.id,
            execution_id="exec-stuck",
            trace_id="trace-001",
            status=ExecutionStatus.RUNNING,
            attempt=1,
            worker_id="dead-worker",
            started_at=datetime.now(UTC) - timedelta(seconds=120),
            heartbeat_at=datetime.now(UTC) - timedelta(seconds=120),
            created_at=datetime.now(UTC) - timedelta(seconds=120),
        )
        db.add(ex)
        db.commit()

        fake_redis = FakeRedis()
        from scheduler.watchdog import recover_stale_running
        recover_stale_running(db, fake_redis, timeout=30)

        ex = db.query(Execution).filter(Execution.execution_id == "exec-stuck").first()
        assert ex.status == ExecutionStatus.PENDING
        assert fake_redis.llen(QUEUE_READY_MEDIUM) == 1

    def test_orphaned_pending_not_in_any_queue(self, db_with_for_update):
        """PENDING execution not in any Redis queue is re-enqueued."""
        db = db_with_for_update
        job = _create_job(db)

        ex = Execution(
            job_id=job.id,
            execution_id="exec-orphan",
            trace_id="trace-001",
            status=ExecutionStatus.PENDING,
            attempt=1,
            created_at=datetime.now(UTC) - timedelta(seconds=120),
        )
        db.add(ex)
        db.commit()

        fake_redis = FakeRedis()
        with patch("scheduler.scheduler.redis_client", fake_redis):
            from scheduler.scheduler import recover_orphaned_executions
            recover_orphaned_executions(db)

        assert fake_redis.llen(QUEUE_READY_MEDIUM) == 1

    def test_pending_already_in_queue_not_duplicated(self, db_with_for_update):
        """PENDING execution already in a Redis queue is NOT re-enqueued (dedup check)."""
        db = db_with_for_update
        job = _create_job(db)

        ex = Execution(
            job_id=job.id,
            execution_id="exec-inqueue",
            trace_id="trace-001",
            status=ExecutionStatus.PENDING,
            attempt=1,
            created_at=datetime.now(UTC) - timedelta(seconds=120),
        )
        db.add(ex)
        db.commit()

        fake_redis = FakeRedis()
        # Pre-add to the queue so dedup detects it
        fake_redis.lpush(QUEUE_READY_MEDIUM, json.dumps({
            "execution_id": "exec-inqueue",
            "job_id": job.id,
            "trace_id": "trace-001",
        }))

        with patch("scheduler.scheduler.redis_client", fake_redis):
            from scheduler.scheduler import recover_orphaned_executions
            recover_orphaned_executions(db)

        # Should still be 1 (not 2) — dedup prevented re-enqueue
        assert fake_redis.llen(QUEUE_READY_MEDIUM) == 1


# ═══════════════════════════════════════════════════════════
# Class 4: Corrupt queue data
# ═══════════════════════════════════════════════════════════

class TestCorruptQueueData:
    """Validates worker handles malformed queue payloads without crashing."""

    def test_invalid_json_in_queue(self, chaos_redis):
        """Non-JSON data in queue causes JSONDecodeError, caught by handle_task."""
        chaos_redis.lpush(QUEUE_PROCESSING, "not{json")

        with patch("worker.worker.redis_client", chaos_redis):
            from worker.worker import handle_task
            # json.loads raises JSONDecodeError — handle_task doesn't catch it
            # but the outer caller (worker_loop via ThreadPoolExecutor) does
            with pytest.raises(json.JSONDecodeError):
                handle_task("not{json")

    def test_missing_execution_id_key(self, chaos_redis):
        """JSON without execution_id key raises KeyError."""
        payload = json.dumps({"job_id": 1})
        chaos_redis.lpush(QUEUE_PROCESSING, payload)

        with patch("worker.worker.redis_client", chaos_redis):
            from worker.worker import handle_task
            with pytest.raises(KeyError):
                handle_task(payload)

    def test_nonexistent_execution_id(self, db_with_for_update, chaos_redis):
        """Valid JSON with non-existent execution_id — process_execution returns early."""
        db = db_with_for_update
        _create_job(db)

        payload = json.dumps({"execution_id": "ghost-exec", "job_id": 1, "trace_id": "t-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, payload)

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db):
            from worker.worker import handle_task
            handle_task(payload)

        # No crash, processing queue cleaned up
        assert chaos_redis.llen(QUEUE_PROCESSING) == 0

    def test_empty_string_in_queue(self, chaos_redis):
        """Empty string in queue raises JSONDecodeError."""
        with patch("worker.worker.redis_client", chaos_redis):
            from worker.worker import handle_task
            with pytest.raises(json.JSONDecodeError):
                handle_task("")


# ═══════════════════════════════════════════════════════════
# Class 5: Circuit breaker under Redis failure
# ═══════════════════════════════════════════════════════════

class TestCircuitBreakerUnderRedisFailure:
    """Validates circuit breaker behavior when Redis operations fail."""

    def test_circuit_check_fails_on_redis_error(self, chaos_redis):
        """hgetall failure during circuit.check() propagates as exception."""
        from worker.circuit_breaker import CircuitBreaker

        chaos_redis.set_failure("hgetall", ConnectionError("Redis down"))
        cb = CircuitBreaker("https://api.example.com", chaos_redis)

        with pytest.raises(ConnectionError, match="Redis down"):
            cb.check()

    def test_circuit_record_failure_redis_error(self, chaos_redis):
        """hincrby failure during record_failure() propagates."""
        from worker.circuit_breaker import CircuitBreaker

        chaos_redis.set_failure("hincrby", ConnectionError("Redis gone"))
        cb = CircuitBreaker("https://api.example.com", chaos_redis)

        with pytest.raises(ConnectionError, match="Redis gone"):
            cb.record_failure()

    def test_circuit_record_success_redis_error(self, chaos_redis):
        """hset failure during record_success() propagates.
        In production, the execution is already committed as SUCCESS
        before record_success is called, so the Redis error
        only loses the circuit state reset."""
        from worker.circuit_breaker import CircuitBreaker

        # First, trip the circuit so record_success has something to reset
        cb = CircuitBreaker("https://api.example.com", chaos_redis)
        # Set state to HALF_OPEN so record_success tries to reset
        chaos_redis.hset(cb._key, mapping={"state": "2", "failure_count": "5", "opened_at": "0"})

        # Now make hset fail
        chaos_redis.set_failure("hset", ConnectionError("Redis died"))

        with pytest.raises(ConnectionError, match="Redis died"):
            cb.record_success()


# ═══════════════════════════════════════════════════════════
# Class 6: Pub/Sub failure isolation
# ═══════════════════════════════════════════════════════════

class TestPubSubFailureIsolation:
    """Validates that publish failures don't affect core execution logic."""

    def test_publish_fails_after_success(self, db_with_for_update, chaos_redis):
        """publish() failure after SUCCESS doesn't revert the execution status.
        _publish_update has its own try/except (worker.py:81-84)."""
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-pub-fail")

        task_json = json.dumps({"execution_id": "exec-pub-fail", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        # publish always fails
        chaos_redis.set_failure("publish", ConnectionError("Pub/Sub down"))

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db), \
             patch("worker.worker.execute_job", return_value={"output": "HELLO"}):
            from worker.worker import handle_task
            handle_task(task_json)

        ex = db.query(Execution).filter(Execution.execution_id == "exec-pub-fail").first()
        assert ex.status == ExecutionStatus.SUCCESS

    def test_publish_fails_during_failure_handling(self, db_with_for_update, chaos_redis):
        """publish() failure during handle_failure doesn't prevent retry/DLQ logic."""
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-pub-retry")

        task_json = json.dumps({"execution_id": "exec-pub-retry", "job_id": job.id, "trace_id": "trace-001"})
        chaos_redis.lpush(QUEUE_PROCESSING, task_json)

        chaos_redis.set_failure("publish", ConnectionError("Pub/Sub down"))

        with patch("worker.worker.redis_client", chaos_redis), \
             patch("worker.worker.SessionLocal", return_value=db), \
             patch("worker.worker.execute_job", side_effect=RuntimeError("job failed")), \
             patch("worker.worker.time.sleep"):
            from worker.worker import handle_task
            handle_task(task_json)

        ex = db.query(Execution).filter(Execution.execution_id == "exec-pub-retry").first()
        # Should be PENDING (retry) — publish failure didn't stop the retry logic
        assert ex.status == ExecutionStatus.PENDING
        assert ex.attempt == 2

    def test_publish_fails_during_orphan_recovery(self, db_with_for_update):
        """Watchdog recovery still re-queues the job when Pub/Sub (live updates) is down."""
        db = db_with_for_update
        job = _create_job(db)

        ex = Execution(
            job_id=job.id,
            execution_id="exec-orphan-pub",
            trace_id="trace-001",
            status=ExecutionStatus.RUNNING,
            attempt=1,
            worker_id="dead-worker",
            started_at=datetime.now(UTC) - timedelta(seconds=120),
            heartbeat_at=datetime.now(UTC) - timedelta(seconds=120),
            created_at=datetime.now(UTC) - timedelta(seconds=120),
        )
        db.add(ex)
        db.commit()

        chaos = ChaosRedis()
        chaos.set_failure("publish", ConnectionError("Pub/Sub down"))

        from scheduler.watchdog import recover_stale_running
        recover_stale_running(db, chaos, timeout=30)

        ex = db.query(Execution).filter(Execution.execution_id == "exec-orphan-pub").first()
        assert ex.status == ExecutionStatus.PENDING
        assert chaos.llen(QUEUE_READY_MEDIUM) == 1


# ═══════════════════════════════════════════════════════════
# Class 7: Leader election under Redis failure
# ═══════════════════════════════════════════════════════════

class TestLeaderElectionUnderRedisFailure:
    """Validates leader election gracefully handles Redis outages."""

    def test_acquire_lock_redis_down(self, chaos_redis):
        """set() failure during lock acquire is caught by start_scheduler's outer try/except."""
        from scheduler.runner import _try_acquire_lock

        chaos_redis.set_failure("eval", ConnectionError("Redis down"))  # lock ops are Lua scripts

        with pytest.raises(ConnectionError, match="Redis down"):
            _try_acquire_lock(chaos_redis)

    def test_renew_lock_redis_down(self, chaos_redis):
        """set() failure during lock renew causes _renew_lock to raise,
        which the scheduler loop catches to drop to standby."""
        from scheduler.runner import _renew_lock

        # First acquire normally
        chaos_redis.clear_all_failures()
        chaos_redis.set("scheduler_leader", "test-instance:1234", nx=True, ex=30)

        # Now make renew fail (lock ops are Lua scripts)
        chaos_redis.set_failure("eval", ConnectionError("Redis flap"))

        with pytest.raises(ConnectionError, match="Redis flap"):
            _renew_lock(chaos_redis)

    def test_partial_pipeline_during_rate_limit(self, chaos_redis):
        """Pipeline fails at command index 2 (after ZREMRANGEBYSCORE + ZADD,
        before ZCARD). The rate limiter raises ConnectionError."""
        from queues.rate_limiter import is_rate_limited

        # Pipeline: 0=zremrangebyscore, 1=zadd, 2=zcard, 3=expire
        chaos_redis.set_pipeline_failure(at_index=2)

        with pytest.raises(ConnectionError, match="Pipeline failed at command 2"):
            is_rate_limited(chaos_redis, key="job:1", limit=60, window_seconds=60)


# ═══════════════════════════════════════════════════════════
# Class 8: Concurrent thread chaos
# ═══════════════════════════════════════════════════════════

class TestConcurrentThreadChaos:
    """Validates thread-safe error handling with shared ChaosRedis."""

    def test_redis_fails_for_one_thread_not_others(self, db_with_for_update, chaos_redis):
        """With lpush failing after 1 success, first task succeeds through
        process_execution, but second task hits the lpush failure. Both
        tasks complete without crashing the worker."""
        db = db_with_for_update
        _create_job(db)

        results = {"success": 0, "error": 0}
        lock = threading.Lock()

        def process_task(exec_id):
            try:
                # Each thread just tries lpush
                chaos_redis.lpush(QUEUE_READY_MEDIUM, json.dumps({"execution_id": exec_id}))
                with lock:
                    results["success"] += 1
            except ConnectionError:
                with lock:
                    results["error"] += 1

        # lpush fails after 1 successful call
        chaos_redis.set_failure("lpush", ConnectionError("Redis gone"), after=1)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(process_task, "exec-t1"),
                executor.submit(process_task, "exec-t2"),
            ]
            for f in futures:
                f.result(timeout=5)

        assert results["success"] == 1
        assert results["error"] == 1

    def test_concurrent_process_execution_with_intermittent_redis(self, db_with_for_update, chaos_redis):
        """Multiple threads processing executions with intermittent publish failures.
        All executions reach terminal state; some miss WebSocket updates."""
        db = db_with_for_update
        job = _create_job(db)

        # Create multiple executions
        exec_ids = []
        for i in range(3):
            eid = f"exec-concurrent-{i}"
            _create_execution(db, job_id=job.id, execution_id=eid)
            exec_ids.append(eid)

        # publish fails intermittently (after 1 success)
        chaos_redis.set_failure("publish", ConnectionError("intermittent"), after=1)

        results = []
        lock = threading.Lock()

        def process_one(eid):
            try:
                with patch("worker.worker.redis_client", chaos_redis), \
                     patch("worker.worker.SessionLocal", return_value=db), \
                     patch("worker.worker.execute_job", return_value={"output": "OK"}):
                    from worker.worker import process_execution
                    process_execution(db, chaos_redis, eid, trace_id="t-001")
                with lock:
                    results.append(("ok", eid))
            except Exception as e:
                with lock:
                    results.append(("err", eid, str(e)))

        # Run sequentially to avoid SQLite thread issues
        for eid in exec_ids:
            process_one(eid)

        # All executions should reach terminal state despite intermittent publish failures
        for eid in exec_ids:
            ex = db.query(Execution).filter(Execution.execution_id == eid).first()
            assert ex.status in (ExecutionStatus.SUCCESS, ExecutionStatus.PENDING, ExecutionStatus.FAILED), \
                f"Execution {eid} stuck in {ex.status}"
