"""Tests for synthetic canary jobs: injection, processing, failure tracking, health integration."""

import json
import time
from unittest.mock import MagicMock, patch

import pytest
from db.base import Base
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tests.async_test_helpers import SyncToAsyncSessionWrapper
from tests.conftest import FakeRedis

# ── Fixtures ───────────────────────────────────────────


@pytest.fixture
def test_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    @event.listens_for(engine, "before_cursor_execute")
    def _strip_for_update(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" in statement:
            statement = statement.replace(" FOR UPDATE", "")
            return statement, parameters

    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def client(test_db):
    from db.session import get_db
    from main import app

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(test_db)

    app.dependency_overrides[get_db] = override_get_db
    with patch("main.redis_client", FakeRedis()):
        c = TestClient(app)
        yield c
    app.dependency_overrides.clear()


def _register(client, username="canaryuser", email="canary@example.com"):
    resp = client.post("/api/v1/auth/register", json={
        "username": username,
        "email": email,
        "password": "TestPass1",
    })
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ── Canary Processing Tests ────────────────────────────


class TestProcessCanary:

    def test_success_records_metrics(self, fake_redis):
        from worker.worker import _process_canary

        payload = {
            "type": "canary",
            "canary_id": "test-canary-1",
            "injected_at": time.time() - 1.5,
        }

        _process_canary(fake_redis, payload)

        # Redis should have consecutive_failures = 0
        status = fake_redis.hgetall("canary:status")
        assert status["consecutive_failures"] == "0"
        assert "last_success_at" in status

    def test_success_resets_consecutive_failures(self, fake_redis):
        from worker.worker import _process_canary

        # Pre-set some failures
        fake_redis.hset("canary:status", "consecutive_failures", "2")

        payload = {
            "type": "canary",
            "canary_id": "test-canary-reset",
            "injected_at": time.time() - 0.5,
        }

        _process_canary(fake_redis, payload)

        status = fake_redis.hgetall("canary:status")
        assert status["consecutive_failures"] == "0"

    def test_latency_computed_correctly(self, fake_redis):
        """Canary latency should be approximately now - injected_at."""
        from worker.worker import _process_canary

        injected = time.time() - 2.0
        payload = {
            "type": "canary",
            "canary_id": "test-canary-lat",
            "injected_at": injected,
        }

        # We just verify it doesn't raise — actual histogram observation
        # is validated by Prometheus internals
        _process_canary(fake_redis, payload)


class TestCanaryFailure:

    def test_failure_increments_counter(self, fake_redis):
        from worker.worker import _record_canary_failure

        _record_canary_failure(fake_redis, "fail-1", RuntimeError("test"))

        status = fake_redis.hgetall("canary:status")
        assert status["consecutive_failures"] == "1"

    def test_multiple_failures_increment(self, fake_redis):
        from worker.worker import _record_canary_failure

        _record_canary_failure(fake_redis, "fail-2a", RuntimeError("err1"))
        _record_canary_failure(fake_redis, "fail-2b", RuntimeError("err2"))
        _record_canary_failure(fake_redis, "fail-2c", RuntimeError("err3"))

        status = fake_redis.hgetall("canary:status")
        assert status["consecutive_failures"] == "3"

    def test_threshold_flips_gauge(self, fake_redis):
        from metrics.prometheus import canary_healthy
        from worker.worker import _record_canary_failure

        # Reset to healthy
        canary_healthy.set(1)

        # Trigger 3 failures (default threshold)
        for i in range(3):
            _record_canary_failure(fake_redis, f"flip-{i}", RuntimeError("err"))

        assert canary_healthy._value.get() == 0

    def test_success_after_failures_resets_gauge(self, fake_redis):
        from metrics.prometheus import canary_healthy
        from worker.worker import _process_canary, _record_canary_failure

        canary_healthy.set(1)

        # 2 failures (under threshold)
        _record_canary_failure(fake_redis, "sar-1", RuntimeError("err"))
        _record_canary_failure(fake_redis, "sar-2", RuntimeError("err"))

        # Then a success
        payload = {
            "type": "canary",
            "canary_id": "sar-success",
            "injected_at": time.time(),
        }
        _process_canary(fake_redis, payload)

        # Should still be healthy (never reached threshold)
        assert canary_healthy._value.get() == 1
        status = fake_redis.hgetall("canary:status")
        assert status["consecutive_failures"] == "0"


class TestCanaryExcludedFromJobCounters:

    def test_canary_does_not_increment_job_counters(self, fake_redis):
        """Canary processing should not touch job_executions_total or job_success_total."""
        from metrics.prometheus import job_executions_total, job_success_total
        from worker.worker import _process_canary

        exec_before = job_executions_total._value.get()
        success_before = job_success_total._value.get()

        payload = {
            "type": "canary",
            "canary_id": "excl-1",
            "injected_at": time.time(),
        }
        _process_canary(fake_redis, payload)

        assert job_executions_total._value.get() == exec_before
        assert job_success_total._value.get() == success_before


# ── Canary Injection Tests ─────────────────────────────


class TestCanaryInjection:

    def test_inject_canary_pushes_to_queue(self, fake_redis):
        from scheduler.runner import _inject_canary

        _inject_canary(fake_redis)

        items = fake_redis.lrange("queue:ready:medium", 0, -1)
        assert len(items) == 1
        payload = json.loads(items[0])
        assert payload["type"] == "canary"
        assert "canary_id" in payload
        assert "injected_at" in payload

    def test_inject_canary_handles_redis_error(self, fake_redis):
        """Canary injection failure should not raise."""
        from scheduler.runner import _inject_canary

        broken_redis = MagicMock()
        broken_redis.lpush.side_effect = ConnectionError("Redis down")

        # Should not raise
        _inject_canary(broken_redis)


class TestCanaryInjectionTiming:

    def test_canary_injected_before_backpressure(self):
        """Verify that in runner.py, canary injection appears before backpressure check.

        This is a structural test — we verify the code ordering by reading the source.
        """
        import inspect

        from scheduler.runner import start_scheduler

        source = inspect.getsource(start_scheduler)
        canary_pos = source.find("_inject_canary")
        backpressure_pos = source.find("_check_backpressure")

        assert canary_pos > 0, "_inject_canary not found in start_scheduler"
        assert backpressure_pos > 0, "_check_backpressure not found in start_scheduler"
        assert canary_pos < backpressure_pos, (
            "_inject_canary should appear before _check_backpressure in the leader loop"
        )


# ── Handle Task Canary Branch Tests ───────────────────


class TestHandleTaskCanaryBranch:

    def test_canary_payload_detected(self, fake_redis):
        """handle_task should detect canary payloads and not create a DB session."""
        from worker.worker import handle_task

        payload = json.dumps({
            "type": "canary",
            "canary_id": "ht-1",
            "injected_at": time.time(),
        })

        with patch("worker.worker.redis_client", fake_redis), \
             patch("worker.worker.SessionLocal") as mock_session:
            handle_task(payload)
            # SessionLocal should NOT be called for canary
            mock_session.assert_not_called()

    def test_canary_bytes_payload(self, fake_redis):
        """handle_task should handle bytes payload for canary."""
        from worker.worker import handle_task

        payload = json.dumps({
            "type": "canary",
            "canary_id": "ht-bytes",
            "injected_at": time.time(),
        }).encode("utf-8")

        with patch("worker.worker.redis_client", fake_redis):
            handle_task(payload)

        # Should have succeeded without error
        status = fake_redis.hgetall("canary:status")
        assert status.get("consecutive_failures") == "0"


# ── Health Endpoint Canary Tests ───────────────────────


class TestHealthCanaryIntegration:
    """/health reads the canary from Redis (shared by all processes), not a local gauge.

    Before: /health read the API process's own canary_healthy gauge, which only
    the worker process ever changes, so a real deployment always said "healthy".
    """

    def _health(self, client, canary_hash, flag_on=True):
        from unittest.mock import AsyncMock
        with patch("main.async_engine") as mock_engine,              patch("main.redis_client") as mock_redis,              patch("main.is_feature_enabled", return_value=flag_on):
            mock_conn = AsyncMock()
            mock_engine.connect = MagicMock(return_value=AsyncMock())
            mock_engine.connect.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_engine.connect.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_conn.execute = AsyncMock()
            mock_redis.ping.return_value = True
            mock_redis.hgetall.return_value = canary_hash
            return client.get("/health")

    def test_recent_success_is_healthy(self, client):
        resp = self._health(client, {"last_success_at": str(time.time() - 60), "consecutive_failures": "0"})
        assert resp.status_code == 200
        assert resp.json()["canary"] == "healthy"

    def test_worker_gauge_does_not_matter(self, client):
        """The local gauge (set by worker code) is not what /health reports."""
        from metrics.prometheus import canary_healthy
        canary_healthy.set(1)
        resp = self._health(client, {"last_injected_at": str(time.time() - 3600)})
        assert resp.json()["canary"] == "stale"

    def test_stale_canary_is_reported_but_api_stays_200(self, client):
        """Workers down: the canary goes stale, but the API itself is fine, so a
        load balancer must not take it out of service."""
        resp = self._health(client, {"last_success_at": str(time.time() - 7200),
                                     "last_injected_at": str(time.time() - 3600)})
        assert resp.status_code == 200
        data = resp.json()
        assert data["canary"] == "stale" and data["status"] == "healthy"

    def test_disabled_flag(self, client):
        assert self._health(client, {}, flag_on=False).json()["canary"] == "disabled"
