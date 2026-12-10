"""Lease fencing (Phase 5c): a run that lost its lease can't record a result.

Scenario: a worker is presumed dead (e.g. cut off from the database long
enough to miss heartbeats), the watchdog recovers its job and hands it to a
new run - but the old worker was alive and finishes anyway. Its success or
failure must be discarded, or it would overwrite the new run's state,
double-retry, or dead-letter a job that is running fine elsewhere.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from db.base import Base
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, text, update
from sqlalchemy.orm import sessionmaker
from worker import worker as w

from tests.conftest import FakeRedis


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'lease.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture
def redis():
    return FakeRedis()


def seed(factory, exec_id="run-1", attempt=1, webhook_url=None):
    with factory() as db:
        job = Job(user_id=1, name="j", task_type="math", payload={"expression": "1"}, webhook_url=webhook_url)
        db.add(job)
        db.commit()
        db.add(Execution(job_id=job.id, execution_id=exec_id, trace_id="t", status=ExecutionStatus.PENDING,
                         attempt=attempt))
        db.commit()
        return job.id


def watchdog_recovers(factory, exec_id):
    """What recover_stale_running does to the row, from another connection."""
    with factory() as other:
        other.execute(update(Execution).where(Execution.execution_id == exec_id).values(
            status=ExecutionStatus.PENDING, attempt=Execution.attempt + 1,
            worker_id=None, heartbeat_at=None, lease_token=None))
        other.commit()


def another_run_took_over(factory, exec_id):
    """The job was recovered AND already started again by a new run."""
    with factory() as other:
        other.execute(update(Execution).where(Execution.execution_id == exec_id).values(
            status=ExecutionStatus.RUNNING, worker_id="new-worker", lease_token="new-lease"))
        other.commit()


def row(factory, exec_id="run-1") -> Execution:
    with factory() as db:
        return db.query(Execution).filter(Execution.execution_id == exec_id).one()


def event_types(factory, exec_id="run-1") -> list[str]:
    with factory() as db:
        return [e.event_type for e in db.query(ExecutionEvent)
                .filter(ExecutionEvent.execution_id == exec_id).order_by(ExecutionEvent.id)]


def stale(outcome: str) -> float:
    return REGISTRY.get_sample_value("worker_stale_results_total", {"outcome": outcome}) or 0.0


def running_gauge() -> float:
    return REGISTRY.get_sample_value("running_executions") or 0.0


def run(factory, redis, job_effect, exec_id="run-1"):
    with factory() as db, \
         patch("worker.worker.is_rate_limited", return_value=False), \
         patch("worker.worker.execute_job", side_effect=job_effect), \
         patch("worker.worker.time.sleep"), \
         patch("services.webhook_service.create_webhook_delivery") as webhook:
        w.process_execution(db, redis, exec_id)
    return webhook


# --- Normal runs ----------------------------------------------------------


class TestLeaseLifecycle:
    def test_each_run_gets_a_unique_lease_that_is_retired_at_the_end(self, factory, redis):
        seed(factory, "run-a")
        seen = {}

        def capture(job):
            seen.setdefault("tokens", []).append(row(factory, "run-a").lease_token)
            return {"result": 1}

        run(factory, redis, capture, "run-a")
        seed(factory, "run-b")
        run(factory, redis, lambda job: seen["tokens"].append(row(factory, "run-b").lease_token) or {"r": 1},
            "run-b")

        a, b = seen["tokens"]
        assert a and b and a != b and len(a) == 36  # uuid4, unique per run
        assert row(factory, "run-a").lease_token is None  # retired on success
        assert row(factory, "run-a").status == ExecutionStatus.SUCCESS

    def test_lease_retired_when_scheduling_a_retry(self, factory, redis):
        seed(factory)

        def boom(job):
            raise RuntimeError("transient")

        run(factory, redis, boom)
        ex = row(factory)
        assert ex.status == ExecutionStatus.PENDING and ex.attempt == 2
        assert ex.lease_token is None


# --- Stale results are discarded ------------------------------------------


class TestStaleResultsDiscarded:
    def test_stale_success_is_discarded(self, factory, redis):
        seed(factory, webhook_url="https://hooks.example.com/x")
        before, gauge = stale("success"), running_gauge()

        def finishes_after_being_recovered(job):
            watchdog_recovers(factory, "run-1")  # presumed dead while it ran
            return {"result": 42}

        webhook = run(factory, redis, finishes_after_being_recovered)

        ex = row(factory)
        assert ex.status == ExecutionStatus.PENDING  # the watchdog's state stands
        assert ex.attempt == 2
        assert "SUCCEEDED" not in event_types(factory)
        assert ex.result is None  # the stale run's output is not recorded either
        webhook.assert_not_called()
        assert stale("success") == before + 1
        assert running_gauge() == gauge  # gauge balanced

    def test_stale_failure_does_not_retry_again(self, factory, redis):
        seed(factory)
        before = stale("failure")

        def fails_after_being_recovered(job):
            watchdog_recovers(factory, "run-1")
            raise RuntimeError("late failure")

        run(factory, redis, fails_after_being_recovered)

        ex = row(factory)
        assert ex.attempt == 2  # not bumped again to 3
        assert ex.status == ExecutionStatus.PENDING
        assert "RETRYING" not in event_types(factory)
        assert all(redis.llen(q) == 0 for q in ("queue:ready:high", "queue:ready:medium", "queue:ready:low"))
        assert stale("failure") == before + 1

    def test_stale_failure_does_not_dead_letter(self, factory, redis):
        seed(factory, attempt=3)  # next failure would exhaust MAX_RETRIES = 3

        def fails_after_being_recovered(job):
            watchdog_recovers(factory, "run-1")
            raise RuntimeError("late failure")

        run(factory, redis, fails_after_being_recovered)

        with factory() as db:
            assert db.query(DeadLetterJob).count() == 0
        assert row(factory).status == ExecutionStatus.PENDING
        assert "DLQ" not in event_types(factory)

    def test_result_discarded_when_a_new_run_already_owns_it(self, factory, redis):
        seed(factory)

        def finishes_after_takeover(job):
            another_run_took_over(factory, "run-1")
            return {"result": 1}

        run(factory, redis, finishes_after_takeover)

        ex = row(factory)
        assert ex.status == ExecutionStatus.RUNNING  # the new run is untouched
        assert (ex.worker_id, ex.lease_token) == ("new-worker", "new-lease")

    def test_timed_out_zombie_cannot_record_failure_after_recovery(self, factory, redis):
        with factory() as db:
            job = Job(user_id=1, name="j", task_type="math", payload={"expression": "1", "timeout": 0.2})
            db.add(job)
            db.commit()
            db.add(Execution(job_id=job.id, execution_id="zombie", trace_id="t",
                             status=ExecutionStatus.PENDING, attempt=1))
            db.commit()

        import threading
        release = threading.Event()

        def hangs(job):
            watchdog_recovers(factory, "zombie")
            release.wait(5)

        try:
            run(factory, redis, hangs, "zombie")
            ex = row(factory, "zombie")
            assert ex.attempt == 2 and ex.status == ExecutionStatus.PENDING
            assert "RETRYING" not in event_types(factory, "zombie")
        finally:
            release.set()

    def test_direct_handle_failure_without_lease_still_works(self, factory, redis):
        """Callers that never took a lease (tests, scripts) keep the old behaviour."""
        job_id = seed(factory)
        with factory() as db:
            ex = db.query(Execution).one()
            ex.status = ExecutionStatus.RUNNING
            db.commit()
            job = db.get(Job, job_id)
            w.handle_failure(db, redis, ex, job, RuntimeError("x"), max_retries=3, base_delay=0)
        assert row(factory).status == ExecutionStatus.PENDING


# --- Real Postgres: no race between the check and the write ----------------


@pytest.mark.integration
class TestFencingPostgres:
    def test_watchdog_cannot_recover_a_row_while_its_result_is_being_written(self, pg_sync_engine):
        from scheduler.watchdog import recover_stale_running

        factory = sessionmaker(bind=pg_sync_engine)
        with factory() as db:
            db.execute(text("TRUNCATE executions, execution_events, jobs, users RESTART IDENTITY CASCADE"))
            db.execute(text("INSERT INTO users (id, username, email, hashed_password, role) "
                            "VALUES (1, 'fence', 'fence@example.com', 'x', 'USER')"))
            job = Job(user_id=1, name="j", task_type="math", payload={"expression": "1"})
            db.add(job)
            db.commit()
            db.add(Execution(job_id=job.id, execution_id="fenced", status=ExecutionStatus.RUNNING, attempt=1,
                             worker_id="w-slow", lease_token="L1",
                             started_at=datetime.now(UTC) - timedelta(minutes=5),
                             heartbeat_at=datetime.now(UTC) - timedelta(minutes=5)))  # looks dead
            db.commit()

        writer = factory()
        try:
            ex = writer.query(Execution).filter(Execution.execution_id == "fenced").one()
            assert w._owns_lease(writer, ex, "L1")  # holds the row lock, like the worker before its write

            with factory() as wd_db:
                result = recover_stale_running(wd_db, FakeRedis(), timeout=30)
            assert result == {"requeued": 0, "dlq": 0}  # skipped (SKIP LOCKED), not recovered

            ex.status = ExecutionStatus.SUCCESS
            ex.lease_token = None
            writer.commit()  # the result lands
        finally:
            writer.close()

        with factory() as db:
            assert db.query(Execution).filter(Execution.execution_id == "fenced").one().status == "SUCCESS"
            assert recover_stale_running(db, FakeRedis(), timeout=30) == {"requeued": 0, "dlq": 0}
            db.execute(text("TRUNCATE executions, execution_events, jobs, users RESTART IDENTITY CASCADE"))
            db.commit()
