"""Delayed queue (Phase 5d): retries wait in Redis, not in a sleeping worker thread."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from constants import (
    QUEUE_DELAYED_HIGH,
    QUEUE_DELAYED_LOW,
    QUEUE_DELAYED_MEDIUM,
    QUEUE_PROCESSING,
    QUEUE_READY_HIGH,
    QUEUE_READY_LOW,
    QUEUE_READY_MEDIUM,
)
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from queues.delay_queue import (
    delayed_execution_ids,
    delayed_sizes,
    promote_due,
    schedule_delayed,
    seconds_until_next_due,
)

from tests.conftest import FakeRedis


def msg(exec_id: str) -> str:
    return json.dumps({"execution_id": exec_id, "job_id": 1, "trace_id": None})


@pytest.fixture
def r():
    fake = FakeRedis()
    fake.now = 1000.0
    return fake


# --- Scheduling ---------------------------------------------------------


class TestSchedule:
    @pytest.mark.parametrize(("priority", "key"), [("HIGH", QUEUE_DELAYED_HIGH), ("MEDIUM", QUEUE_DELAYED_MEDIUM),
                                                   ("LOW", QUEUE_DELAYED_LOW), ("bogus", QUEUE_DELAYED_MEDIUM)])
    def test_goes_to_the_priority_set_with_due_time(self, r, priority, key):
        due = schedule_delayed(r, priority, msg("a"), 7.5)
        assert due == 1007.5
        assert r.zrange(key, 0, -1, withscores=True) == [(msg("a"), 1007.5)]

    def test_rescheduling_moves_due_time_without_duplicates(self, r):
        schedule_delayed(r, "MEDIUM", msg("a"), 10)
        schedule_delayed(r, "MEDIUM", msg("a"), 30)
        assert r.zrange(QUEUE_DELAYED_MEDIUM, 0, -1, withscores=True) == [(msg("a"), 1030.0)]

    def test_negative_delay_is_due_now(self, r):
        assert schedule_delayed(r, "LOW", msg("a"), -5) == 1000.0


# --- Promotion ----------------------------------------------------------


class TestPromote:
    def test_only_due_members_move_to_the_matching_ready_list(self, r):
        schedule_delayed(r, "HIGH", msg("h"), 1)
        schedule_delayed(r, "LOW", msg("l"), 1)
        schedule_delayed(r, "MEDIUM", msg("later"), 60)
        r.now = 1002.0

        assert promote_due(r) == 2
        assert r.lrange(QUEUE_READY_HIGH, 0, -1) == [msg("h")]
        assert r.lrange(QUEUE_READY_LOW, 0, -1) == [msg("l")]
        assert r.llen(QUEUE_READY_MEDIUM) == 0
        assert r.zcard(QUEUE_DELAYED_MEDIUM) == 1  # still waiting

    def test_nothing_due(self, r):
        schedule_delayed(r, "MEDIUM", msg("a"), 5)
        assert promote_due(r) == 0
        assert r.llen(QUEUE_READY_MEDIUM) == 0

    def test_earliest_due_is_consumed_first(self, r):
        schedule_delayed(r, "MEDIUM", msg("second"), 2)
        schedule_delayed(r, "MEDIUM", msg("first"), 1)
        r.now = 1010.0
        promote_due(r)
        # Workers consume from the tail (RPOPLPUSH):
        assert r.rpoplpush(QUEUE_READY_MEDIUM, QUEUE_PROCESSING) == msg("first")
        assert r.rpoplpush(QUEUE_READY_MEDIUM, QUEUE_PROCESSING) == msg("second")

    def test_limit_per_priority(self, r):
        for i in range(5):
            schedule_delayed(r, "MEDIUM", msg(f"m{i}"), 0)
        assert promote_due(r, limit=3) == 3
        assert promote_due(r, limit=3) == 2


class TestInspection:
    def test_seconds_until_next_due(self, r):
        assert seconds_until_next_due(r) is None
        schedule_delayed(r, "LOW", msg("a"), 30)
        schedule_delayed(r, "HIGH", msg("b"), 4)
        assert seconds_until_next_due(r) == 4.0
        r.now = 1010.0
        assert seconds_until_next_due(r) == 0.0  # overdue

    def test_delayed_execution_ids_ignores_garbage(self, r):
        schedule_delayed(r, "HIGH", msg("x"), 1)
        schedule_delayed(r, "LOW", msg("y"), 1)
        r.zadd(QUEUE_DELAYED_MEDIUM, {"not json": 1})
        assert delayed_execution_ids(r) == {"x", "y"}

    def test_sizes(self, r):
        schedule_delayed(r, "HIGH", msg("x"), 1)
        assert delayed_sizes(r) == {QUEUE_DELAYED_HIGH: 1, QUEUE_DELAYED_MEDIUM: 0, QUEUE_DELAYED_LOW: 0}


# --- Bug 2 regression: retrying jobs were run twice ----------------------


class TestOrphanRecoveryRespectsDelayedJobs:
    def _pending(self, db, exec_id):
        job = Job(user_id=1, name="j", task_type="math", payload={"expression": "1"})
        db.add(job)
        db.commit()
        db.add(Execution(job_id=job.id, execution_id=exec_id, status=ExecutionStatus.PENDING, attempt=2,
                         created_at=datetime.now(UTC) - timedelta(minutes=10)))
        db.commit()
        return job

    def test_job_waiting_for_its_retry_is_not_requeued(self, db, r):
        job = self._pending(db, "backing-off")
        schedule_delayed(r, "MEDIUM", json.dumps({"execution_id": "backing-off", "job_id": job.id,
                                                  "trace_id": None}), 60)
        with patch("scheduler.scheduler.redis_client", r):
            from scheduler.scheduler import recover_orphaned_executions
            recover_orphaned_executions(db)
        assert r.llen(QUEUE_READY_MEDIUM) == 0  # previously: re-queued -> ran twice

    def test_truly_orphaned_job_is_still_recovered(self, db, r):
        self._pending(db, "lost")
        with patch("scheduler.scheduler.redis_client", r):
            from scheduler.scheduler import recover_orphaned_executions
            recover_orphaned_executions(db)
        assert r.llen(QUEUE_READY_MEDIUM) == 1


# --- Scheduler loop ------------------------------------------------------


class TestSchedulerLoop:
    def test_promotes_every_cycle_and_wakes_for_next_due(self, fake_redis):
        import scheduler.runner as runner

        runner.SHUTDOWN = False
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                runner.SHUTDOWN = True

        with patch.object(runner, "_renew_lock", return_value=True), \
             patch.object(runner, "run_scheduler_once", return_value=0), \
             patch.object(runner, "recover_stale_running"), \
             patch.object(runner, "recover_orphaned_executions"), \
             patch.object(runner, "_inject_canary"), \
             patch.object(runner, "promote_due", return_value=0) as promote, \
             patch.object(runner, "seconds_until_next_due", return_value=1.2), \
             patch.object(runner, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner, "time") as mock_time:
            mock_time.monotonic.return_value = 1000.0
            mock_time.sleep = sleep
            runner.start_scheduler(redis=fake_redis)

        assert promote.call_count == 3
        assert all(s <= 1.2 for s in sleeps)  # never sleeps past the next due retry


# --- Real Redis: the actual Lua ------------------------------------------


@pytest.mark.integration
class TestDelayQueueRealRedis:
    def test_due_time_uses_redis_clock_and_promotes_when_due(self, real_redis):
        schedule_delayed(real_redis, "MEDIUM", msg("real"), 0.4)
        assert promote_due(real_redis) == 0
        assert 0 < seconds_until_next_due(real_redis) <= 0.4
        time.sleep(0.5)
        assert promote_due(real_redis) == 1
        assert real_redis.lrange(QUEUE_READY_MEDIUM, 0, -1) == [msg("real")]
        assert seconds_until_next_due(real_redis) is None

    def test_concurrent_promoters_move_each_member_exactly_once(self, real_redis):
        for i in range(500):
            schedule_delayed(real_redis, "MEDIUM", msg(f"c{i}"), 0)
        barrier = threading.Barrier(2)
        counts = []

        def promoter():
            barrier.wait()
            total = 0
            while (n := promote_due(real_redis, limit=50)):
                total += n
            counts.append(total)

        threads = [threading.Thread(target=promoter) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ready = real_redis.lrange(QUEUE_READY_MEDIUM, 0, -1)
        assert sum(counts) == 500
        assert len(ready) == 500 and len(set(ready)) == 500  # no duplicates, nothing lost
        assert real_redis.zcard(QUEUE_DELAYED_MEDIUM) == 0

    def test_survives_script_cache_flush(self, real_redis):
        schedule_delayed(real_redis, "HIGH", msg("f"), 0)
        real_redis.script_flush()  # e.g. Redis restarted: EVALSHA misses, falls back to EVAL
        assert promote_due(real_redis) == 1
