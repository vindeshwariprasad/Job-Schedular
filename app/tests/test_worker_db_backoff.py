"""Worker backs off while the database is unreachable.

Before: during a Postgres outage the worker claimed a job, failed to reach the
database, pushed it back and immediately claimed it again (~7-10 error lines
per second, measured). Now connection errors pause claiming with exponential
backoff (1 s -> 30 s); the first success resets it.
"""

import json
from unittest.mock import MagicMock

import pytest
from prometheus_client import REGISTRY
from sqlalchemy.exc import DBAPIError, OperationalError
from worker import worker as w

from tests.conftest import FakeRedis


@pytest.fixture(autouse=True)
def fresh_backoff(monkeypatch):
    monkeypatch.setattr(w, "_db_backoff", w._DatabaseBackoff())
    monkeypatch.setattr(w, "SHUTDOWN", False)
    monkeypatch.setattr(w, "update_queue_metrics", lambda r: None)
    yield


def db_down():
    return OperationalError("SELECT 1", {}, Exception("connection refused"))


class TestClassification:
    def test_connection_errors_count(self):
        assert w._is_db_connection_error(db_down())
        invalidated = DBAPIError("SELECT 1", {}, Exception("x"), connection_invalidated=True)
        assert w._is_db_connection_error(invalidated)

    def test_job_errors_do_not(self):
        assert not w._is_db_connection_error(RuntimeError("API call failed: 500"))
        assert not w._is_db_connection_error(ValueError("bad payload"))


class TestBackoffState:
    def test_grows_exponentially_and_caps(self):
        b = w._DatabaseBackoff()
        delays = [b.failure() for _ in range(8)]
        assert delays[:5] == [1.0, 2.0, 4.0, 8.0, 16.0]
        assert max(delays) == w.REDIS_BACKOFF_MAX
        assert b.remaining() > 0

    def test_success_resets(self):
        b = w._DatabaseBackoff()
        b.failure()
        b.success()
        assert b.remaining() == 0
        assert b.failure() == 1.0  # starts small again

    def test_failures_are_counted(self):
        before = REGISTRY.get_sample_value("worker_loop_errors_total", {"kind": "database"}) or 0.0
        w._DatabaseBackoff().failure()
        after = REGISTRY.get_sample_value("worker_loop_errors_total", {"kind": "database"})
        assert after == before + 1


class TestHandleTask:
    TASK = json.dumps({"execution_id": "e-1", "job_id": 1, "trace_id": "t"})

    def _run(self, monkeypatch, effect):
        fake = FakeRedis()
        monkeypatch.setattr(w, "redis_client", fake)
        monkeypatch.setattr(w, "SessionLocal", lambda: MagicMock())
        monkeypatch.setattr(w, "process_execution", MagicMock(side_effect=effect))
        w.handle_task(self.TASK)
        return fake

    def test_database_outage_requeues_the_task_and_starts_backoff(self, monkeypatch):
        fake = self._run(monkeypatch, db_down())
        assert fake.lrange("queue:ready:medium", 0, -1) == [self.TASK]  # nothing lost
        assert w._db_backoff.remaining() > 0

    def test_ordinary_job_error_does_not_start_backoff(self, monkeypatch):
        self._run(monkeypatch, RuntimeError("something else"))
        assert w._db_backoff.remaining() == 0

    def test_success_clears_backoff(self, monkeypatch):
        w._db_backoff.failure()
        self._run(monkeypatch, None)
        assert w._db_backoff.remaining() == 0


class TestWorkerLoop:
    def test_no_claims_while_backing_off(self, monkeypatch):
        """The loop sleeps out the backoff instead of claiming jobs it can't run."""
        claims, sleeps = [], []

        def sleep(seconds):
            sleeps.append(seconds)
            w.SHUTDOWN = True

        monkeypatch.setattr(w, "_claim_next_task", lambda r: claims.append(1))
        monkeypatch.setattr(w, "_sleep_unless_shutdown", sleep)
        monkeypatch.setattr(w, "HeartbeatManager", MagicMock())
        w._db_backoff.failure()

        w.worker_loop(FakeRedis())

        assert claims == []
        assert sleeps and 0 < sleeps[0] <= 1.0
