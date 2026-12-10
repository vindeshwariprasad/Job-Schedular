"""Worker heartbeat (Phase 5a): proof of life for running jobs."""

import threading
import time
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from config import validate_heartbeat_config
from db.base import Base
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.user import User
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from worker import worker as w
from worker.heartbeat import HeartbeatManager

OLD = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def file_db(tmp_path):
    """File-backed SQLite so the heartbeat thread and the test share data safely."""
    engine = create_engine(f"sqlite:///{tmp_path / 'hb.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    engine.dispose()


def _seed(factory, rows):
    """rows: list of (execution_id, status, worker_id). Heartbeats start at OLD."""
    with factory() as db:
        # A real owner row: Postgres enforces jobs.user_id -> users.id.
        user = User(username=f"hb-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password="x")
        db.add(user)
        db.commit()
        job = Job(user_id=user.id, name="j", task_type="math", payload={"expression": "1"})
        db.add(job)
        db.commit()
        for exec_id, status, worker_id in rows:
            db.add(Execution(job_id=job.id, execution_id=exec_id, status=status, attempt=1,
                             worker_id=worker_id, heartbeat_at=OLD))
        db.commit()
        return job.id


def _heartbeat_of(factory, exec_id):
    with factory() as db:
        hb = db.query(Execution.heartbeat_at).filter(Execution.execution_id == exec_id).scalar()
    return hb.replace(tzinfo=UTC) if hb is not None and hb.tzinfo is None else hb


def _failures() -> float:
    return REGISTRY.get_sample_value("worker_heartbeat_failures_total") or 0.0


# --- Config -------------------------------------------------------------


class TestConfig:
    def test_defaults_are_valid(self):
        validate_heartbeat_config()  # 10s / 30s

    @pytest.mark.parametrize(("interval", "timeout"), [(10, 19), (10, 10), (0, 30), (-1, 30)])
    def test_rejects_unsafe_settings(self, interval, timeout):
        with pytest.raises(ValueError):
            validate_heartbeat_config(interval, timeout)

    def test_exactly_two_intervals_allowed(self):
        validate_heartbeat_config(10, 20)


# --- Manager ------------------------------------------------------------


class TestHeartbeatManager:
    def test_register_and_unregister(self):
        hb = HeartbeatManager("w1", 10, MagicMock())
        hb.register("a")
        hb.register("b")
        hb.register("a")
        assert hb.active() == ["a", "b"]
        assert REGISTRY.get_sample_value("worker_heartbeat_active") == 2
        hb.unregister("a")
        hb.unregister("never-registered")  # harmless
        assert hb.active() == ["b"]

    def test_no_registered_jobs_means_no_database_call(self):
        factory = MagicMock()
        assert HeartbeatManager("w1", 10, factory).beat_once() == 0
        factory.assert_not_called()

    def test_updates_only_registered_running_jobs_owned_by_this_worker(self, file_db):
        _seed(file_db, [
            ("mine-running", ExecutionStatus.RUNNING, "w1"),
            ("other-worker", ExecutionStatus.RUNNING, "w2"),
            ("mine-finished", ExecutionStatus.SUCCESS, "w1"),
            ("mine-unregistered", ExecutionStatus.RUNNING, "w1"),
        ])
        hb = HeartbeatManager("w1", 10, file_db)
        for exec_id in ("mine-running", "other-worker", "mine-finished"):
            hb.register(exec_id)

        assert hb.beat_once() == 1
        assert _heartbeat_of(file_db, "mine-running") > OLD
        # A job recovered and handed to another worker must not be kept alive:
        assert _heartbeat_of(file_db, "other-worker") == OLD
        assert _heartbeat_of(file_db, "mine-finished") == OLD
        assert _heartbeat_of(file_db, "mine-unregistered") == OLD

    def test_one_query_for_many_jobs(self, file_db):
        _seed(file_db, [(f"e{i}", ExecutionStatus.RUNNING, "w1") for i in range(10)])
        statements = []
        hb = HeartbeatManager("w1", 10, file_db)
        for i in range(10):
            hb.register(f"e{i}")
        engine = file_db.kw["bind"]

        def count(conn, cursor, statement, *args):
            if statement.lstrip().upper().startswith("UPDATE"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            assert hb.beat_once() == 10
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert len(statements) == 1

    def test_database_error_is_logged_not_raised(self):
        def broken():
            raise OSError("database unreachable")

        hb = HeartbeatManager("w1", 10, broken)
        hb.register("x")
        before = _failures()
        assert hb.beat_once() == 0  # must not raise
        assert _failures() == before + 1

    def test_thread_keeps_heartbeats_fresh(self, file_db):
        _seed(file_db, [("long-job", ExecutionStatus.RUNNING, "w1")])
        hb = HeartbeatManager("w1", 0.05, file_db)
        hb.register("long-job")
        hb.start()
        try:
            deadline = time.monotonic() + 3
            while _heartbeat_of(file_db, "long-job") == OLD and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            hb.stop()
        assert _heartbeat_of(file_db, "long-job") > OLD

    def test_stop_is_prompt_even_with_long_interval(self):
        hb = HeartbeatManager("w1", 3600, MagicMock())
        hb.start()
        started = time.monotonic()
        hb.stop()
        assert time.monotonic() - started < 2
        assert not hb._thread.is_alive()

    def test_thread_survives_failures(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            raise OSError("down")

        hb = HeartbeatManager("w1", 0.02, flaky)
        hb.register("x")
        hb.start()
        time.sleep(0.2)
        alive = hb._thread.is_alive()
        hb.stop()
        assert alive and calls["n"] >= 3


# --- Worker integration -------------------------------------------------


class TestWorkerIntegration:
    def _pending(self, db, job_id, exec_id):
        db.add(Execution(job_id=job_id, execution_id=exec_id, status=ExecutionStatus.PENDING, attempt=1))
        db.commit()

    def test_running_row_gets_owner_and_first_heartbeat(self, db, sample_job_math, fake_redis):
        self._pending(db, sample_job_math.id, "owned")

        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", return_value={"result": 1}):
            w.process_execution(db, fake_redis, "owned")

        # Set in the same commit that marked the row RUNNING, and kept afterwards
        # as a record of which worker ran it.
        ex = db.query(Execution).filter(Execution.execution_id == "owned").one()
        assert ex.status == ExecutionStatus.SUCCESS
        assert ex.worker_id == w.WORKER_ID
        assert ex.heartbeat_at is not None

    def test_registered_only_while_the_job_runs(self, db, sample_job_math, fake_redis, monkeypatch):
        self._pending(db, sample_job_math.id, "tracked")
        hb = HeartbeatManager(w.WORKER_ID, 10, MagicMock())
        monkeypatch.setattr(w, "_heartbeat", hb)
        during = {}

        def run_job(job):
            during["active"] = hb.active()
            return {"result": 1}

        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", side_effect=run_job):
            w.process_execution(db, fake_redis, "tracked")

        assert during["active"] == ["tracked"]
        assert hb.active() == []

    def test_unregistered_when_job_fails(self, db, sample_job_math, fake_redis, monkeypatch):
        self._pending(db, sample_job_math.id, "failing")
        hb = HeartbeatManager(w.WORKER_ID, 10, MagicMock())
        monkeypatch.setattr(w, "_heartbeat", hb)

        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", side_effect=RuntimeError("boom")), \
             patch("worker.worker.time.sleep"):
            w.process_execution(db, fake_redis, "failing")

        assert hb.active() == []

    def test_timed_out_job_stops_heartbeating(self, db, sample_job_math, fake_redis, monkeypatch):
        sample_job_math.payload = {"expression": "1", "timeout": 0.2}
        db.commit()
        self._pending(db, sample_job_math.id, "hung")
        hb = HeartbeatManager(w.WORKER_ID, 10, MagicMock())
        monkeypatch.setattr(w, "_heartbeat", hb)
        release = threading.Event()

        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", side_effect=lambda job: release.wait(5)), \
             patch("worker.worker.time.sleep"):
            w.process_execution(db, fake_redis, "hung")
        try:
            # The job thread is still alive (hung), but it no longer heartbeats.
            assert hb.active() == []
        finally:
            release.set()

    def test_no_manager_means_no_heartbeat(self, db, sample_job_math, fake_redis, monkeypatch):
        monkeypatch.setattr(w, "_heartbeat", None)
        self._pending(db, sample_job_math.id, "plain")
        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", return_value={"result": 1}):
            w.process_execution(db, fake_redis, "plain")  # must not fail
        assert db.query(Execution).filter(Execution.execution_id == "plain").one().status == ExecutionStatus.SUCCESS

    def test_worker_loop_starts_and_stops_heartbeat(self, monkeypatch, fake_redis):
        created = []

        class FakeManager:
            def __init__(self, worker_id, interval, factory):
                self.worker_id, self.started, self.stopped = worker_id, False, False
                created.append(self)

            def start(self):
                self.started = True

            def stop(self):
                self.stopped = True

        monkeypatch.setattr(w, "HeartbeatManager", FakeManager)
        monkeypatch.setattr(w, "SHUTDOWN", True)  # exit the loop immediately
        monkeypatch.setattr(w, "_heartbeat", None)  # restored after the test
        w.worker_loop(fake_redis)

        assert len(created) == 1
        assert created[0].worker_id == w.WORKER_ID
        assert created[0].started and created[0].stopped
        assert w._heartbeat is None  # the loop cleared its manager on shutdown

    def test_worker_id_is_unique_per_process_start(self):
        host_pid, _, suffix = w.WORKER_ID.rpartition(":")
        assert host_pid and len(suffix) == 8


# --- Real Postgres ------------------------------------------------------


@pytest.mark.integration
class TestHeartbeatPostgres:
    def test_uses_database_clock(self, pg_db):
        # Sessions join pg_db's outer transaction via savepoints, so the
        # heartbeat's commit is real for this test but rolled back afterwards
        # (other integration tests expect a clean database).
        factory = sessionmaker(bind=pg_db.connection(), join_transaction_mode="create_savepoint")
        _seed(factory, [("pg-run", ExecutionStatus.RUNNING, "w-pg")])
        hb = HeartbeatManager("w-pg", 10, factory)
        hb.register("pg-run")

        assert hb.beat_once() == 1
        with factory() as db:
            written, db_now = db.execute(text(
                "SELECT heartbeat_at, now() FROM executions WHERE execution_id = 'pg-run'")).one()
        # Written by Postgres now() (inside one transaction, now() is the
        # transaction's timestamp), not by the worker's own clock.
        assert written == db_now

    def test_watchdog_index_is_partial_on_running(self, pg_sync_engine):
        with pg_sync_engine.connect() as conn:
            indexdef = conn.execute(text(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_executions_running_heartbeat'")).scalar()
        assert indexdef and "heartbeat_at" in indexdef and "RUNNING" in indexdef
