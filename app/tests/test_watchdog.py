"""Heartbeat watchdog (Phase 5b): recover jobs whose worker died."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import scheduler.watchdog as wd
from constants import QUEUE_FAILED, QUEUE_PROCESSING, QUEUE_READY_HIGH, QUEUE_READY_MEDIUM
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from db.models.retry_policy import RetryPolicy
from prometheus_client import REGISTRY
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from tests.conftest import FakeRedis

TIMEOUT = 30


def ago(seconds: float) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


def recovered(outcome: str) -> float:
    return REGISTRY.get_sample_value("watchdog_recovered_total", {"outcome": outcome}) or 0.0


def make_job(db, priority="MEDIUM", webhook_url=None, max_retries=None, user_id=1):
    job = Job(user_id=user_id, name="j", task_type="math", payload={"expression": "1"},
              priority=priority, webhook_url=webhook_url)
    db.add(job)
    db.commit()
    if max_retries is not None:
        db.add(RetryPolicy(job_id=job.id, max_retries=max_retries, base_delay_seconds=1))
        db.commit()
    return job


def make_exec(db, job, exec_id, *, status=ExecutionStatus.RUNNING, heartbeat=None, started=None,
              attempt=1, worker="dead-worker"):
    ex = Execution(job_id=job.id, execution_id=exec_id, trace_id=f"t-{exec_id}", status=status, attempt=attempt,
                   worker_id=worker, heartbeat_at=heartbeat, started_at=started or ago(300),
                   lease_token="lease-1")
    db.add(ex)
    db.commit()
    return ex


def get(db, exec_id) -> Execution:
    db.expire_all()
    return db.query(Execution).filter(Execution.execution_id == exec_id).one()


def events(db, exec_id) -> list[tuple[str, dict]]:
    rows = db.query(ExecutionEvent).filter(ExecutionEvent.execution_id == exec_id).order_by(ExecutionEvent.id).all()
    return [(r.event_type, json.loads(r.metadata_json or "{}")) for r in rows]


@pytest.fixture
def redis():
    return FakeRedis()


# --- Which rows are recovered -------------------------------------------


class TestDetection:
    def test_stale_heartbeat_is_requeued(self, db, redis):
        job = make_job(db)
        make_exec(db, job, "stale", heartbeat=ago(TIMEOUT + 30), attempt=1)
        before = recovered("requeued")

        result = wd.recover_stale_running(db, redis, timeout=TIMEOUT)

        ex = get(db, "stale")
        assert result == {"requeued": 1, "dlq": 0}
        assert ex.status == ExecutionStatus.PENDING
        assert ex.attempt == 2  # the crash counts as an attempt
        assert (ex.worker_id, ex.heartbeat_at, ex.lease_token) == (None, None, None)
        assert "stopped heartbeating" in ex.error
        assert redis.lrange(QUEUE_READY_MEDIUM, 0, -1) == [
            json.dumps({"execution_id": "stale", "job_id": job.id, "trace_id": "t-stale"})]
        assert recovered("requeued") == before + 1

    def test_recovered_event_records_the_lost_worker(self, db, redis):
        job = make_job(db)
        make_exec(db, job, "evt", heartbeat=ago(120), worker="host-a:123:abcd1234")
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        (etype, meta), = events(db, "evt")
        assert etype == "RECOVERED"
        assert meta["reason"] == "heartbeat_lost"
        assert meta["previous_worker"] == "host-a:123:abcd1234"
        assert meta["attempt"] == 2

    def test_fresh_heartbeat_is_left_alone(self, db, redis):
        """A long job (started 5 min ago) that is still heartbeating must not be touched."""
        job = make_job(db)
        make_exec(db, job, "alive", heartbeat=ago(5), started=ago(300))
        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT) == {"requeued": 0, "dlq": 0}
        ex = get(db, "alive")
        assert ex.status == ExecutionStatus.RUNNING and ex.attempt == 1 and ex.worker_id == "dead-worker"

    @pytest.mark.parametrize("status", [ExecutionStatus.PENDING, ExecutionStatus.SUCCESS,
                                        ExecutionStatus.FAILED, ExecutionStatus.BLOCKED])
    def test_only_running_rows_are_considered(self, db, redis, status):
        job = make_job(db)
        make_exec(db, job, "other", status=status, heartbeat=ago(600))
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        assert get(db, "other").status == status

    def test_rows_without_heartbeat_fall_back_to_started_at(self, db, redis):
        """Rows from before the heartbeat deploy (heartbeat_at NULL)."""
        job = make_job(db)
        make_exec(db, job, "legacy-old", heartbeat=None, started=ago(600))
        make_exec(db, job, "legacy-new", heartbeat=None, started=ago(5))
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        assert get(db, "legacy-old").status == ExecutionStatus.PENDING
        assert get(db, "legacy-new").status == ExecutionStatus.RUNNING

    def test_priority_queue_respected(self, db, redis):
        job = make_job(db, priority="HIGH")
        make_exec(db, job, "urgent", heartbeat=ago(120))
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        assert redis.llen(QUEUE_READY_HIGH) == 1
        assert redis.llen(QUEUE_READY_MEDIUM) == 0

    def test_dead_workers_claim_removed_from_processing(self, db, redis):
        job = make_job(db)
        make_exec(db, job, "claimed", heartbeat=ago(120))
        # Built with a different key order than queue_payload(): matched by id, not string.
        redis.lpush(QUEUE_PROCESSING, json.dumps({"trace_id": "t-claimed", "job_id": job.id,
                                                  "execution_id": "claimed"}))
        redis.lpush(QUEUE_PROCESSING, json.dumps({"execution_id": "someone-else", "job_id": 9}))
        redis.lpush(QUEUE_PROCESSING, "not json")

        wd.recover_stale_running(db, redis, timeout=TIMEOUT)

        remaining = redis.lrange(QUEUE_PROCESSING, 0, -1)
        assert all("claimed" not in item for item in remaining)
        assert len(remaining) == 2


# --- Poison pill: retries exhausted -> DLQ -------------------------------


class TestDeadLetter:
    def test_exhausted_retries_go_to_dlq(self, db, redis):
        job = make_job(db)
        make_exec(db, job, "poison", heartbeat=ago(120), attempt=3)  # MAX_RETRIES = 3
        before = recovered("dlq")

        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT) == {"requeued": 0, "dlq": 1}

        ex = get(db, "poison")
        assert ex.status == ExecutionStatus.FAILED
        assert ex.attempt == 4
        assert ex.lease_token is None
        assert db.query(DeadLetterJob).filter(DeadLetterJob.execution_id == "poison").count() == 1
        assert [e[0] for e in events(db, "poison")] == ["FAILED", "DLQ"]
        dlq_meta = events(db, "poison")[1][1]
        # The explicit reason must win over the details passed alongside it:
        assert dlq_meta["reason"] == "heartbeat_lost_retries_exhausted"
        assert dlq_meta["previous_worker"] == "dead-worker" and dlq_meta["max_retries"] == 3
        assert redis.lrange(QUEUE_FAILED, 0, -1) == ["poison"]
        assert redis.llen(QUEUE_READY_MEDIUM) == 0  # not re-queued
        assert recovered("dlq") == before + 1

    def test_job_retry_policy_is_used(self, db, redis):
        job = make_job(db, max_retries=1)
        make_exec(db, job, "strict", heartbeat=ago(120), attempt=1)
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        assert get(db, "strict").status == ExecutionStatus.FAILED

    def test_dlq_sends_webhook(self, db, redis):
        job = make_job(db, webhook_url="https://hooks.example.com/x")
        make_exec(db, job, "hooked", heartbeat=ago(120), attempt=3)
        with patch("services.webhook_service.create_webhook_delivery") as create:
            wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        create.assert_called_once()
        assert create.call_args[0][2].execution_id == "hooked"


# --- Batching, transactions, failures -----------------------------------


class TestBatchingAndFailures:
    def test_many_stale_rows_across_batches(self, db, redis, monkeypatch):
        monkeypatch.setattr(wd, "BATCH_SIZE", 10)
        job = make_job(db)
        for i in range(25):
            make_exec(db, job, f"b{i}", heartbeat=ago(120))
        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT) == {"requeued": 25, "dlq": 0}
        assert redis.llen(QUEUE_READY_MEDIUM) == 25

    def test_per_run_cap_is_strict(self, db, redis, monkeypatch):
        monkeypatch.setattr(wd, "BATCH_SIZE", 10)
        monkeypatch.setattr(wd, "MAX_PER_RUN", 15)
        job = make_job(db)
        for i in range(40):
            make_exec(db, job, f"c{i}", heartbeat=ago(120))
        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT)["requeued"] == 15
        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT)["requeued"] == 15  # next run continues
        assert wd.recover_stale_running(db, redis, timeout=TIMEOUT)["requeued"] == 10

    def test_one_commit_per_batch(self, db, redis):
        job = make_job(db)
        for i in range(5):
            make_exec(db, job, f"tx{i}", heartbeat=ago(120))
        commits = []

        def on_commit(session):
            commits.append(1)

        event.listen(db, "after_commit", on_commit)
        try:
            wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        finally:
            event.remove(db, "after_commit", on_commit)
        assert len(commits) == 1

    def test_redis_down_after_commit_does_not_raise_and_row_stays_pending(self, db, monkeypatch):
        job = make_job(db)
        make_exec(db, job, "no-redis", heartbeat=ago(120))
        broken = FakeRedis()
        broken.lpush = MagicMock(side_effect=ConnectionError("redis down"))

        wd.recover_stale_running(db, broken, timeout=TIMEOUT)  # must not raise

        ex = get(db, "no-redis")
        assert ex.status == ExecutionStatus.PENDING  # committed; orphan recovery re-enqueues it later

    def test_uses_database_clock_not_worker_clock(self, db, redis, monkeypatch):
        """The cutoff comes from the DB's now(); skew the DB clock to prove it."""
        job = make_job(db)
        make_exec(db, job, "skewed", heartbeat=ago(10))
        # DB says it is 1 hour later than this machine thinks:
        monkeypatch.setattr(wd, "_db_now", lambda db: datetime.now(UTC) + timedelta(hours=1))
        wd.recover_stale_running(db, redis, timeout=TIMEOUT)
        assert get(db, "skewed").status == ExecutionStatus.PENDING

    def test_db_now_handles_sqlite_text(self, db):
        now = wd._db_now(db)
        assert now.tzinfo is not None
        assert abs((now - datetime.now(UTC)).total_seconds()) < 5


# --- Scheduler integration ----------------------------------------------


class TestSchedulerLoop:
    def test_watchdog_runs_on_first_leader_cycle(self, fake_redis):
        import scheduler.runner as runner

        runner.SHUTDOWN = False

        def run_once(db):
            runner.SHUTDOWN = True
            return 0

        with patch.object(runner, "_renew_lock", return_value=True), \
             patch.object(runner, "run_scheduler_once", side_effect=run_once), \
             patch.object(runner, "recover_stale_running") as watchdog, \
             patch.object(runner, "recover_orphaned_executions"), \
             patch.object(runner, "_inject_canary"), \
             patch.object(runner, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner, "time") as mock_time:
            mock_time.monotonic.return_value = 1000.0
            mock_time.sleep = MagicMock()
            runner.start_scheduler(redis=fake_redis)

        watchdog.assert_called_once()

    def _run_cycles(self, fake_redis, monkeypatch, n, run_once_effect):
        import scheduler.runner as runner

        runner.SHUTDOWN = False
        monkeypatch.setattr(runner, "WATCHDOG_INTERVAL", 2)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= n:
                runner.SHUTDOWN = True

        with patch.object(runner, "_renew_lock", return_value=True), \
             patch.object(runner, "run_scheduler_once", side_effect=run_once_effect), \
             patch.object(runner, "recover_stale_running"), \
             patch.object(runner, "recover_orphaned_executions"), \
             patch.object(runner, "_inject_canary"), \
             patch.object(runner, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner, "time") as mock_time:
            mock_time.monotonic.return_value = 1000.0
            mock_time.sleep = sleep
            runner.start_scheduler(redis=fake_redis)
        return sleeps, runner

    def test_idle_backoff_never_oversleeps_the_watchdog(self, fake_redis, monkeypatch):
        sleeps, runner = self._run_cycles(fake_redis, monkeypatch, 8, lambda db: 0)  # idle cycles
        # Unbounded, idle backoff would grow towards MAX_SLEEP (10s).
        assert max(sleeps) <= 2
        assert min(sleeps) >= runner.MIN_SLEEP

    def test_error_backoff_is_not_shortened(self, fake_redis, monkeypatch):
        def boom(db):
            raise RuntimeError("database down")

        sleeps, runner = self._run_cycles(fake_redis, monkeypatch, 8, boom)
        # Failed cycles keep the normal error backoff (no tight retry loop).
        assert sleeps == sorted(sleeps)
        assert max(sleeps) > 2

    def test_scheduler_refuses_unsafe_heartbeat_config(self, fake_redis, monkeypatch):
        import scheduler.runner as runner

        def unsafe():
            raise ValueError("HEARTBEAT_TIMEOUT too small")

        monkeypatch.setattr(runner, "validate_heartbeat_config", unsafe)
        with pytest.raises(ValueError):
            runner.start_scheduler(redis=fake_redis)


# --- Real Postgres: locking ---------------------------------------------


@pytest.mark.integration
class TestWatchdogPostgres:
    @pytest.fixture
    def pg(self, pg_sync_engine):
        factory = sessionmaker(bind=pg_sync_engine)
        with factory() as db:
            db.execute(text("TRUNCATE executions, execution_events, dead_letter_jobs, retry_policies, "
                            "jobs, users RESTART IDENTITY CASCADE"))
            db.execute(text("INSERT INTO users (id, username, email, hashed_password, role) "
                            "VALUES (1, 'wd', 'wd@example.com', 'x', 'USER')"))
            db.commit()
        yield factory
        with factory() as db:  # leave the shared DB clean for other integration tests
            db.execute(text("TRUNCATE executions, execution_events, dead_letter_jobs, retry_policies, "
                            "jobs, users RESTART IDENTITY CASCADE"))
            db.commit()

    def test_locked_row_is_skipped_not_waited_on(self, pg):
        with pg() as db:
            job = make_job(db)
            for name in ("free-1", "locked", "free-2"):
                make_exec(db, job, name, heartbeat=ago(120))

        holder = pg()
        holder.execute(text("SELECT id FROM executions WHERE execution_id = 'locked' FOR UPDATE"))
        try:
            with pg() as db:
                started = time.monotonic()
                result = wd.recover_stale_running(db, FakeRedis(), timeout=TIMEOUT)
                elapsed = time.monotonic() - started
        finally:
            holder.rollback()
            holder.close()

        assert result["requeued"] == 2
        assert elapsed < 5  # SKIP LOCKED: did not block on the held row
        with pg() as db:
            assert get(db, "locked").status == ExecutionStatus.RUNNING

    def test_two_concurrent_watchdogs_recover_each_row_once(self, pg):
        with pg() as db:
            job = make_job(db)
            for i in range(60):
                make_exec(db, job, f"race{i}", heartbeat=ago(120))

        redis = FakeRedis()
        results, errors = [], []
        barrier = threading.Barrier(2)

        def run():
            try:
                with pg() as db:
                    barrier.wait()
                    results.append(wd.recover_stale_running(db, redis, timeout=TIMEOUT))
            except Exception as e:  # pragma: no cover - surfaced below
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert sum(r["requeued"] for r in results) == 60  # no row recovered twice
        with pg() as db:
            attempts = db.execute(text("SELECT DISTINCT attempt FROM executions")).scalars().all()
            assert attempts == [2]  # each incremented exactly once
            recovered_events = db.execute(text(
                "SELECT count(*) FROM execution_events WHERE event_type = 'RECOVERED'")).scalar()
            assert recovered_events == 60
