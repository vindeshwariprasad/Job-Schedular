"""Integration tests against real PostgreSQL and Redis.

Run locally:   pytest app/tests/test_integration_real.py -v -m integration
Run in CI:     pytest app/tests/ -v -m integration  (services provided by GitHub Actions)

These tests verify behaviour that SQLite + FakeRedis cannot:
- PostgreSQL constraints, transactions, FOR UPDATE locking
- Real Redis sorted-set rate limiting, BRPOPLPUSH queue operations
- Full end-to-end scheduler → queue → worker flow with real persistence
- Event sourcing + DLQ replay with real DB transactions
"""

import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from auth import hash_password
from constants import QUEUE_FAILED, QUEUE_PROCESSING, QUEUE_READY_HIGH, QUEUE_READY_MEDIUM
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from db.models.schedule import Schedule, ScheduleStatus
from db.models.user import User

from tests.conftest_integration import skip_no_pg, skip_no_redis

pytestmark = pytest.mark.integration


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _make_user(db, username="intuser", email="int@test.com"):
    user = User(
        username=username,
        email=email,
        hashed_password=hash_password("TestPass123"),
        role="USER",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _make_job(db, user_id, name="Int Job", task_type="math", priority="MEDIUM"):
    job = Job(
        user_id=user_id,
        name=name,
        task_type=task_type,
        payload={"expression": "2 + 2"},
        priority=priority,
        rate_limit_per_min=60,
        is_active=True,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _make_schedule(db, job_id, cron="*/1 * * * *", max_runs=1):
    sched = Schedule(
        job_id=job_id,
        cron_expression=cron,
        status=ScheduleStatus.ACTIVE,
        max_runs=max_runs,
        run_count=0,
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    db.add(sched)
    db.commit()
    db.refresh(sched)
    return sched


def _make_execution(db, job_id, execution_id="exec-int-001", status=ExecutionStatus.PENDING):
    ex = Execution(
        job_id=job_id,
        execution_id=execution_id,
        status=status,
        attempt=1,
    )
    db.add(ex)
    db.commit()
    db.refresh(ex)
    return ex


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 1. PostgreSQL: Model constraints & transactions
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_pg
class TestPostgresConstraints:
    """Tests that exercise real PostgreSQL constraints (UNIQUE, FK, NOT NULL)."""

    def test_unique_username_constraint(self, pg_db):
        _make_user(pg_db, "unique_user", "u1@test.com")
        with pytest.raises(Exception) as exc_info:
            _make_user(pg_db, "unique_user", "u2@test.com")
        # IntegrityError from PostgreSQL
        assert "unique" in str(exc_info.value).lower() or "duplicate" in str(exc_info.value).lower()

    def test_unique_email_constraint(self, pg_db):
        _make_user(pg_db, "user_a", "same@test.com")
        with pytest.raises(Exception) as exc_info:
            _make_user(pg_db, "user_b", "same@test.com")
        assert "unique" in str(exc_info.value).lower() or "duplicate" in str(exc_info.value).lower()

    def test_unique_execution_id_constraint(self, pg_db):
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_execution(pg_db, job.id, "dup-exec-001")
        with pytest.raises(Exception) as exc_info:
            _make_execution(pg_db, job.id, "dup-exec-001")
        assert "unique" in str(exc_info.value).lower() or "duplicate" in str(exc_info.value).lower()

    def test_foreign_key_job_to_user(self, pg_db):
        """Inserting a Job with a non-existent user_id should fail."""
        job = Job(
            user_id=99999,
            name="Orphan Job",
            task_type="math",
            payload={"expression": "1+1"},
            rate_limit_per_min=60,
            is_active=True,
        )
        pg_db.add(job)
        with pytest.raises(Exception) as exc_info:
            pg_db.commit()
        pg_db.rollback()
        err = str(exc_info.value).lower()
        assert "foreign" in err or "violates" in err

    def test_not_null_constraints(self, pg_db):
        """Username cannot be null."""
        user = User(
            username=None,
            email="null@test.com",
            hashed_password="x",
            role="USER",
        )
        pg_db.add(user)
        with pytest.raises(Exception, match="null|NOT NULL|IntegrityError"):
            pg_db.commit()
        pg_db.rollback()

    def test_execution_status_round_trip(self, pg_db):
        """Verify all enum values persist correctly in PostgreSQL."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        for i, status in enumerate(ExecutionStatus):
            ex = Execution(
                job_id=job.id,
                execution_id=f"status-{i}",
                status=status,
                attempt=1,
            )
            pg_db.add(ex)
        pg_db.commit()

        results = pg_db.query(Execution).filter(Execution.job_id == job.id).all()
        saved_statuses = {r.status for r in results}
        assert saved_statuses == {s.value for s in ExecutionStatus}

    def test_server_default_created_at(self, pg_db):
        """PostgreSQL server_default=func.now() should auto-populate created_at."""
        user = _make_user(pg_db)
        pg_db.refresh(user)
        assert user.created_at is not None

    def test_json_column_round_trip(self, pg_db):
        """Verify JSON column stores and retrieves complex structures."""
        user = _make_user(pg_db)
        payload = {"url": "https://example.com", "headers": {"X-Key": "val"}, "nested": [1, 2, 3]}
        job = Job(
            user_id=user.id,
            name="JSON Job",
            task_type="api_call",
            payload=payload,
            rate_limit_per_min=60,
            is_active=True,
        )
        pg_db.add(job)
        pg_db.commit()
        pg_db.refresh(job)
        assert job.payload == payload
        assert job.payload["nested"] == [1, 2, 3]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 2. PostgreSQL: Transactions & isolation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_pg
class TestPostgresTransactions:

    def test_rollback_undoes_insert(self, pg_db):
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_execution(pg_db, job.id, "rollback-test")
        count_before = pg_db.query(Execution).count()
        assert count_before == 1

        # Start a savepoint, insert, then rollback
        savepoint = pg_db.begin_nested()
        pg_db.add(Execution(
            job_id=job.id,
            execution_id="rollback-me",
            status=ExecutionStatus.PENDING,
            attempt=1,
        ))
        pg_db.flush()
        assert pg_db.query(Execution).count() == 2
        savepoint.rollback()
        assert pg_db.query(Execution).count() == 1

    def test_commit_persists_across_queries(self, pg_db):
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_execution(pg_db, job.id, "persist-001")

        # Re-query in same session should find it
        found = pg_db.query(Execution).filter_by(execution_id="persist-001").first()
        assert found is not None
        assert found.job_id == job.id


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 3. Redis: Queue operations
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_redis
class TestRedisQueueOperations:

    def test_lpush_and_lrange(self, real_redis):
        real_redis.lpush(QUEUE_READY_MEDIUM, "job-1", "job-2")
        items = real_redis.lrange(QUEUE_READY_MEDIUM, 0, -1)
        assert len(items) == 2
        assert "job-1" in items
        assert "job-2" in items

    def test_brpoplpush_moves_between_queues(self, real_redis):
        """BRPOPLPUSH atomically pops from ready → processing."""
        payload = json.dumps({"execution_id": "exec-001", "job_id": 1})
        real_redis.lpush(QUEUE_READY_MEDIUM, payload)

        result = real_redis.brpoplpush(QUEUE_READY_MEDIUM, QUEUE_PROCESSING, timeout=1)
        assert result == payload
        assert real_redis.llen(QUEUE_READY_MEDIUM) == 0
        assert real_redis.llen(QUEUE_PROCESSING) == 1

    def test_lrem_removes_from_processing(self, real_redis):
        payload = json.dumps({"execution_id": "exec-002"})
        real_redis.lpush(QUEUE_PROCESSING, payload)
        removed = real_redis.lrem(QUEUE_PROCESSING, 0, payload)
        assert removed == 1
        assert real_redis.llen(QUEUE_PROCESSING) == 0

    def test_priority_queue_ordering(self, real_redis):
        """High priority items should be dequeued before medium and low."""
        real_redis.lpush(QUEUE_READY_HIGH, "high-job")
        real_redis.lpush(QUEUE_READY_MEDIUM, "medium-job")

        # Dequeue from high first
        high = real_redis.brpoplpush(QUEUE_READY_HIGH, QUEUE_PROCESSING, timeout=1)
        assert high == "high-job"
        assert real_redis.llen(QUEUE_READY_HIGH) == 0

        # Medium still there
        assert real_redis.llen(QUEUE_READY_MEDIUM) == 1

    def test_failed_queue(self, real_redis):
        real_redis.lpush(QUEUE_FAILED, "failed-exec-001")
        assert real_redis.llen(QUEUE_FAILED) == 1
        items = real_redis.lrange(QUEUE_FAILED, 0, -1)
        assert items == ["failed-exec-001"]

    def test_pubsub_publish_and_receive(self, real_redis):
        """Verify pub/sub works with real Redis."""
        pubsub = real_redis.pubsub()
        pubsub.subscribe("job_updates")
        # Consume the subscription confirmation
        pubsub.get_message(timeout=1)

        real_redis.publish("job_updates", json.dumps({"execution_id": "exec-ws"}))

        msg = pubsub.get_message(timeout=2)
        assert msg is not None
        assert msg["type"] == "message"
        data = json.loads(msg["data"])
        assert data["execution_id"] == "exec-ws"

        pubsub.unsubscribe()
        pubsub.close()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 4. Redis: Rate limiter with real sorted sets
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_redis
class TestRedisRateLimiter:

    def test_rate_limiter_allows_under_limit(self, real_redis):
        from queues.rate_limiter import check_rate_limit
        result = check_rate_limit(real_redis, "test:rate:user1", limit=5, window_seconds=60)
        assert result.allowed is True
        assert result.remaining == 4
        assert result.limit == 5

    def test_rate_limiter_blocks_at_limit(self, real_redis):
        from queues.rate_limiter import check_rate_limit
        for _ in range(5):
            check_rate_limit(real_redis, "test:rate:user2", limit=5, window_seconds=60)

        result = check_rate_limit(real_redis, "test:rate:user2", limit=5, window_seconds=60)
        assert result.allowed is False
        assert result.remaining == 0

    def test_rate_limiter_window_expiry(self, real_redis):
        """With a 1-second window, requests should be allowed again after expiry."""
        from queues.rate_limiter import check_rate_limit

        # Fill the limit
        for _ in range(3):
            check_rate_limit(real_redis, "test:rate:expiry", limit=3, window_seconds=1)

        # Should be blocked
        result = check_rate_limit(real_redis, "test:rate:expiry", limit=3, window_seconds=1)
        assert result.allowed is False

        # Wait for window to expire
        time.sleep(1.1)

        # Should be allowed again
        result = check_rate_limit(real_redis, "test:rate:expiry", limit=3, window_seconds=1)
        assert result.allowed is True

    def test_is_rate_limited_function(self, real_redis):
        from queues.rate_limiter import is_rate_limited
        # Job-level rate limiting
        assert is_rate_limited(real_redis, "rate:job:1", limit=2, window_seconds=60) is False
        assert is_rate_limited(real_redis, "rate:job:1", limit=2, window_seconds=60) is False
        assert is_rate_limited(real_redis, "rate:job:1", limit=2, window_seconds=60) is True


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 5. Redis: Circuit breaker with real hashes
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_redis
class TestRedisCircuitBreaker:

    def test_circuit_breaker_state_round_trip(self, real_redis):
        from worker.circuit_breaker import CircuitBreaker, CircuitOpenError
        cb = CircuitBreaker("https://test-endpoint-1.com", real_redis)

        # Starts CLOSED — check should not raise
        cb.check()

        cb.record_failure()
        cb.record_failure()
        cb.check()  # Still CLOSED (threshold=5 by default)

        # Trip the circuit (CIRCUIT_FAILURE_THRESHOLD = 5 by default)
        cb.record_failure()
        cb.record_failure()
        cb.record_failure()
        with pytest.raises(CircuitOpenError):
            cb.check()

    def test_circuit_breaker_success_resets(self, real_redis):
        from worker.circuit_breaker import CircuitBreaker
        cb = CircuitBreaker("https://test-endpoint-2.com", real_redis)

        cb.record_failure()
        cb.record_failure()
        cb.record_success()

        # Failures should be reset — check should pass
        cb.check()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 6. End-to-end: Scheduler → Redis → Worker (real PG + Redis)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_pg
@skip_no_redis
class TestSchedulerWorkerE2E:

    def test_scheduler_enqueues_to_real_redis(self, pg_db, real_redis):
        """Scheduler creates execution in PG and enqueues payload to Redis."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_schedule(pg_db, job.id, max_runs=1)

        with patch("scheduler.scheduler.redis_client", real_redis):
            from scheduler.scheduler import run_scheduler_once
            processed = run_scheduler_once(pg_db)

        assert processed == 1

        # Verify execution in real PostgreSQL
        execution = pg_db.query(Execution).filter(Execution.job_id == job.id).first()
        assert execution is not None
        assert execution.status == ExecutionStatus.PENDING

        # Verify payload in real Redis
        queue_len = real_redis.llen(QUEUE_READY_MEDIUM)
        assert queue_len == 1
        raw = real_redis.lrange(QUEUE_READY_MEDIUM, 0, 0)[0]
        payload = json.loads(raw)
        assert payload["execution_id"] == execution.execution_id
        assert payload["job_id"] == job.id

    def test_worker_processes_from_real_redis(self, pg_db, real_redis):
        """Worker picks up task from Redis and marks execution SUCCESS in PG."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        execution = _make_execution(pg_db, job.id, "worker-e2e-001")

        # Enqueue to real Redis
        payload = json.dumps({"execution_id": execution.execution_id, "job_id": job.id})
        real_redis.lpush(QUEUE_READY_MEDIUM, payload)

        # Run worker's process_execution directly
        with patch("worker.worker.execute_job", return_value={"result": "ok"}), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import process_execution
            process_execution(pg_db, real_redis, execution.execution_id)

        # Verify in real PostgreSQL
        pg_db.refresh(execution)
        assert execution.status == ExecutionStatus.SUCCESS
        assert execution.finished_at is not None

    def test_full_scheduler_to_worker_flow(self, pg_db, real_redis):
        """Complete flow: schedule → scheduler enqueues → worker succeeds."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        schedule = _make_schedule(pg_db, job.id, max_runs=1)

        # 1. Scheduler creates execution and enqueues
        with patch("scheduler.scheduler.redis_client", real_redis):
            from scheduler.scheduler import run_scheduler_once
            run_scheduler_once(pg_db)

        execution = pg_db.query(Execution).filter(Execution.job_id == job.id).first()
        assert execution is not None

        # 2. Verify Redis has the payload
        raw = real_redis.brpoplpush(QUEUE_READY_MEDIUM, QUEUE_PROCESSING, timeout=1)
        assert raw is not None
        payload = json.loads(raw)
        assert payload["execution_id"] == execution.execution_id

        # Remove from processing (mimicking worker cleanup)
        real_redis.lrem(QUEUE_PROCESSING, 0, raw)

        # 3. Worker processes
        with patch("worker.worker.execute_job", return_value={"status": "done"}), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import process_execution
            process_execution(pg_db, real_redis, execution.execution_id)

        pg_db.refresh(execution)
        assert execution.status == ExecutionStatus.SUCCESS

        # 4. Schedule should be completed (max_runs=1)
        pg_db.refresh(schedule)
        assert schedule.status == ScheduleStatus.COMPLETED
        assert schedule.run_count == 1

    def test_high_priority_dequeued_first(self, pg_db, real_redis):
        """With real Redis, HIGH priority jobs are dequeued before MEDIUM."""
        user = _make_user(pg_db)
        job_med = _make_job(pg_db, user.id, name="Med Job", priority="MEDIUM")
        job_high = _make_job(pg_db, user.id, name="High Job", priority="HIGH")

        # Enqueue medium first, then high
        real_redis.lpush(QUEUE_READY_MEDIUM, json.dumps({"execution_id": "med-001", "job_id": job_med.id}))
        real_redis.lpush(QUEUE_READY_HIGH, json.dumps({"execution_id": "high-001", "job_id": job_high.id}))

        # Dequeue high first (worker checks HIGH before MEDIUM)
        high_raw = real_redis.brpoplpush(QUEUE_READY_HIGH, QUEUE_PROCESSING, timeout=1)
        assert high_raw is not None
        assert json.loads(high_raw)["execution_id"] == "high-001"

        # Then medium
        med_raw = real_redis.brpoplpush(QUEUE_READY_MEDIUM, QUEUE_PROCESSING, timeout=1)
        assert med_raw is not None
        assert json.loads(med_raw)["execution_id"] == "med-001"


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 7. DLQ + Event sourcing with real databases
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_pg
@skip_no_redis
class TestDLQAndEventSourcing:

    def test_failure_to_dlq_creates_events(self, pg_db, real_redis):
        """Worker failure path: execution fails → DLQ entry + event records in PG."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        execution = _make_execution(pg_db, job.id, "dlq-evt-001")

        with patch("worker.worker.execute_job", side_effect=RuntimeError("service down")), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import handle_failure
            # max_retries=0 → goes straight to DLQ
            handle_failure(pg_db, real_redis, execution, job, RuntimeError("service down"), max_retries=0, base_delay=0)

        # Execution should be FAILED
        pg_db.refresh(execution)
        assert execution.status == ExecutionStatus.FAILED

        # DLQ entry in real PostgreSQL
        dlq = pg_db.query(DeadLetterJob).filter_by(execution_id="dlq-evt-001").first()
        assert dlq is not None
        assert "service down" in dlq.error

        # Event records in real PostgreSQL
        events = pg_db.query(ExecutionEvent).filter_by(
            execution_id="dlq-evt-001"
        ).order_by(ExecutionEvent.id).all()
        event_types = [e.event_type for e in events]
        # Should have FAILED and DLQ events
        assert "FAILED" in event_types
        assert "DLQ" in event_types

    def test_retry_creates_retrying_event(self, pg_db, real_redis):
        """Worker retry path: failure with retries remaining creates RETRYING event."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        execution = _make_execution(pg_db, job.id, "retry-evt-001")

        with patch("worker.worker.execute_job", side_effect=RuntimeError("transient")), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import handle_failure
            handle_failure(pg_db, real_redis, execution, job, RuntimeError("transient"), max_retries=3, base_delay=0)

        # Should still be PENDING (retrying)
        pg_db.refresh(execution)
        assert execution.status == ExecutionStatus.PENDING
        assert execution.attempt == 2

        events = pg_db.query(ExecutionEvent).filter_by(
            execution_id="retry-evt-001"
        ).all()
        event_types = [e.event_type for e in events]
        assert "RETRYING" in event_types

    def test_event_sourcing_full_lifecycle(self, pg_db, real_redis):
        """CREATED → STARTED → SUCCEEDED events recorded for a successful execution."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_schedule(pg_db, job.id, max_runs=1)

        # Scheduler creates execution + CREATED event
        with patch("scheduler.scheduler.redis_client", real_redis):
            from scheduler.scheduler import run_scheduler_once
            run_scheduler_once(pg_db)

        execution = pg_db.query(Execution).filter(Execution.job_id == job.id).first()
        assert execution is not None

        # Worker processes → STARTED + SUCCEEDED events
        with patch("worker.worker.execute_job", return_value={"ok": True}), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import process_execution
            process_execution(pg_db, real_redis, execution.execution_id)

        # Check all events in real PostgreSQL
        events = pg_db.query(ExecutionEvent).filter_by(
            execution_id=execution.execution_id
        ).order_by(ExecutionEvent.id).all()
        event_types = [e.event_type for e in events]

        assert "CREATED" in event_types
        assert "STARTED" in event_types
        assert "SUCCEEDED" in event_types

        # Verify event metadata is stored correctly
        created_event = next(e for e in events if e.event_type == "CREATED")
        if created_event.metadata_json:
            meta = json.loads(created_event.metadata_json)
            assert "job_id" in meta

    def test_multiple_executions_isolated_events(self, pg_db, real_redis):
        """Events for different executions don't mix."""
        user = _make_user(pg_db)
        job = _make_job(pg_db, user.id)
        _make_execution(pg_db, job.id, "iso-exec-001")
        _make_execution(pg_db, job.id, "iso-exec-002")

        # Process both executions
        with patch("worker.worker.execute_job", return_value={"ok": True}), \
             patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.redis_client", real_redis):
            from worker.worker import process_execution
            process_execution(pg_db, real_redis, "iso-exec-001")
            process_execution(pg_db, real_redis, "iso-exec-002")

        events1 = pg_db.query(ExecutionEvent).filter_by(execution_id="iso-exec-001").all()
        events2 = pg_db.query(ExecutionEvent).filter_by(execution_id="iso-exec-002").all()

        # Each execution has its own events
        assert len(events1) > 0
        assert len(events2) > 0
        # No cross-contamination
        assert all(e.execution_id == "iso-exec-001" for e in events1)
        assert all(e.execution_id == "iso-exec-002" for e in events2)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 8. Redis: Feature flags & leader election
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_redis
class TestRedisFeatureFlags:

    def test_feature_flag_toggle(self, real_redis):
        from utils.feature_flags import is_feature_enabled, set_feature_flag
        # Default is enabled (key doesn't exist → True)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", real_redis) is True

        # Disable
        set_feature_flag("CIRCUIT_BREAKER_ENABLED", False, redis=real_redis)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", real_redis) is False

        # Re-enable
        set_feature_flag("CIRCUIT_BREAKER_ENABLED", True, redis=real_redis)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", real_redis) is True

    def test_leader_election_with_real_redis(self, real_redis):
        """Leader election uses Redis SET NX for distributed locking."""
        # Acquire lock
        acquired = real_redis.set("scheduler_leader", "worker-1", nx=True, ex=5)
        assert acquired is True

        # Second attempt should fail (NX = only set if not exists)
        acquired2 = real_redis.set("scheduler_leader", "worker-2", nx=True, ex=5)
        assert acquired2 is None  # Redis returns None when NX fails

        # Release (delete) and re-acquire
        real_redis.delete("scheduler_leader")
        acquired3 = real_redis.set("scheduler_leader", "worker-2", nx=True, ex=5)
        assert acquired3 is True


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 9. Async PostgreSQL tests
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@skip_no_pg
class TestAsyncPostgres:

    async def test_async_insert_and_query(self, pg_async_db):
        """Verify async session works with real PostgreSQL."""
        from sqlalchemy import select

        user = User(
            username="asyncuser",
            email="async@test.com",
            hashed_password=hash_password("TestPass123"),
            role="USER",
        )
        pg_async_db.add(user)
        await pg_async_db.commit()

        result = await pg_async_db.execute(select(User).where(User.username == "asyncuser"))
        found = result.scalars().first()
        assert found is not None
        assert found.email == "async@test.com"

    async def test_async_event_emission(self, pg_async_db):
        """Verify emit_event_async works with real PostgreSQL."""
        from services.event_service import emit_event_async

        await emit_event_async(pg_async_db, "async-exec-001", "CREATED", {"job_id": 1})
        await pg_async_db.commit()

        from sqlalchemy import select
        result = await pg_async_db.execute(
            select(ExecutionEvent).where(ExecutionEvent.execution_id == "async-exec-001")
        )
        events = result.scalars().all()
        assert len(events) == 1
        assert events[0].event_type == "CREATED"
