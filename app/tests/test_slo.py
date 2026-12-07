"""Tests for the SLI/SLO framework: computation logic and /admin/slo endpoint."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from db.base import Base
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.user import User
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


def _register_admin(client, username="slouser", email="slo@example.com"):
    """Register a user and override get_current_user to return an ADMIN mock."""
    from unittest.mock import MagicMock

    from auth import get_current_user
    from main import app

    resp = client.post("/api/v1/auth/register", json={
        "username": username,
        "email": email,
        "password": "TestPass1",
    })
    token = resp.json()["access_token"]
    user_id = resp.json()["user"]["id"]

    admin = MagicMock(spec=User)
    admin.id = user_id
    admin.role = "ADMIN"
    app.dependency_overrides[get_current_user] = lambda: admin

    return {"Authorization": f"Bearer {token}"}


def _create_job(test_db, user_id, name="SLOJob"):
    job = Job(user_id=user_id, name=name, task_type="api_call", payload={})
    test_db.add(job)
    test_db.commit()
    return job


def _add_execution(test_db, job_id, status, exec_id,
                    started_at=None, finished_at=None,
                    schedule_delay_seconds=None, created_at=None):
    ex = Execution(
        job_id=job_id,
        execution_id=exec_id,
        status=status,
        attempt=1,
        started_at=started_at,
        finished_at=finished_at,
        schedule_delay_seconds=schedule_delay_seconds,
    )
    test_db.add(ex)
    test_db.commit()
    # Manually update created_at if specified (server_default may override)
    if created_at is not None:
        ex.created_at = created_at
        test_db.commit()
    return ex


# ── SLO Endpoint Tests ────────────────────────────────


class TestSLOEndpoint:

    def test_requires_auth(self, client):
        resp = client.get("/api/v1/admin/dlq/slo")
        assert resp.status_code in (401, 403)

    def test_returns_200_with_structure(self, client):
        headers = _register_admin(client)
        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "windows" in data
        assert "error_budget" in data
        assert "24h" in data["windows"]
        assert "7d" in data["windows"]
        assert "30d" in data["windows"]

    def test_empty_db_returns_null_values(self, client):
        headers = _register_admin(client)
        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        data = resp.json()
        w = data["windows"]["24h"]
        assert w["success_rate"]["current"] is None
        assert w["success_rate"]["total"] == 0
        assert w["latency_p99_seconds"]["current"] is None
        assert w["schedule_timeliness"]["current"] is None

    def test_error_budget_empty(self, client):
        headers = _register_admin(client)
        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        data = resp.json()
        eb = data["error_budget"]
        assert eb["total_executions"] == 0
        assert eb["exhausted"] is False


class TestSuccessRate:

    def test_all_success(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        for i in range(10):
            _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, f"sr-s-{i}")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        data = resp.json()
        sr = data["windows"]["24h"]["success_rate"]
        assert sr["current"] == 1.0
        assert sr["total"] == 10
        assert sr["successful"] == 10
        assert sr["failed"] == 0
        assert sr["compliant"] is True

    def test_mixed_results(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        for i in range(8):
            _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, f"sr-m-s{i}")
        for i in range(2):
            _add_execution(test_db, job.id, ExecutionStatus.FAILED, f"sr-m-f{i}")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        sr = resp.json()["windows"]["24h"]["success_rate"]
        assert sr["current"] == 0.8
        assert sr["total"] == 10
        assert sr["successful"] == 8
        assert sr["failed"] == 2

    def test_excludes_non_terminal(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, "sr-nt-s1")
        _add_execution(test_db, job.id, ExecutionStatus.PENDING, "sr-nt-p1")
        _add_execution(test_db, job.id, ExecutionStatus.RUNNING, "sr-nt-r1")
        _add_execution(test_db, job.id, ExecutionStatus.BLOCKED, "sr-nt-b1")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        sr = resp.json()["windows"]["24h"]["success_rate"]
        # Only the SUCCESS execution should be counted
        assert sr["total"] == 1
        assert sr["current"] == 1.0


class TestLatencyP99:

    def test_computes_p99(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        now = datetime.now(UTC)
        # Create 100 executions with durations 1s to 100s
        for i in range(1, 101):
            _add_execution(
                test_db, job.id, ExecutionStatus.SUCCESS, f"lat-{i}",
                started_at=now - timedelta(seconds=i),
                finished_at=now - timedelta(seconds=i) + timedelta(seconds=i),
            )

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        lat = resp.json()["windows"]["24h"]["latency_p99_seconds"]
        assert lat["current"] is not None
        # P99 of 1..100 should be around 99-100
        assert lat["current"] >= 99.0

    def test_no_completed_executions(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)
        # Execution without started_at/finished_at
        _add_execution(test_db, job.id, ExecutionStatus.PENDING, "lat-none")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        lat = resp.json()["windows"]["24h"]["latency_p99_seconds"]
        assert lat["current"] is None


class TestTimeliness:

    def test_all_on_time(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        for i in range(5):
            _add_execution(
                test_db, job.id, ExecutionStatus.SUCCESS, f"tl-on-{i}",
                schedule_delay_seconds=float(i),  # 0-4 seconds, all under 30
            )

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        tl = resp.json()["windows"]["24h"]["schedule_timeliness"]
        assert tl["current"] == 1.0
        assert tl["total_scheduled"] == 5
        assert tl["on_time"] == 5
        assert tl["compliant"] is True

    def test_some_late(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        # 3 on-time, 2 late
        for i in range(3):
            _add_execution(
                test_db, job.id, ExecutionStatus.SUCCESS, f"tl-mix-on-{i}",
                schedule_delay_seconds=5.0,
            )
        for i in range(2):
            _add_execution(
                test_db, job.id, ExecutionStatus.SUCCESS, f"tl-mix-late-{i}",
                schedule_delay_seconds=60.0,
            )

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        tl = resp.json()["windows"]["24h"]["schedule_timeliness"]
        assert tl["total_scheduled"] == 5
        assert tl["on_time"] == 3
        assert tl["current"] == 0.6

    def test_ignores_null_delays(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        # DLQ replay — no schedule_delay_seconds
        _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, "tl-null-1")
        # Scheduled execution
        _add_execution(
            test_db, job.id, ExecutionStatus.SUCCESS, "tl-null-2",
            schedule_delay_seconds=2.0,
        )

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        tl = resp.json()["windows"]["24h"]["schedule_timeliness"]
        assert tl["total_scheduled"] == 1  # Only the one with delay


class TestErrorBudget:

    def test_budget_calculation(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        # 1000 executions: 998 success, 2 failed
        for i in range(998):
            _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, f"eb-s-{i}")
        for i in range(2):
            _add_execution(test_db, job.id, ExecutionStatus.FAILED, f"eb-f-{i}")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        eb = resp.json()["error_budget"]
        assert eb["total_executions"] == 1000
        # 99.9% target over 1000 = 1.0 allowed failure
        assert eb["allowed_failures"] == 1.0
        assert eb["actual_failures"] == 2
        assert eb["exhausted"] is True

    def test_budget_not_exhausted(self, client, test_db):
        headers = _register_admin(client)
        user = test_db.query(User).first()
        job = _create_job(test_db, user.id)

        for i in range(100):
            _add_execution(test_db, job.id, ExecutionStatus.SUCCESS, f"eb-ok-{i}")

        resp = client.get("/api/v1/admin/dlq/slo", headers=headers)
        eb = resp.json()["error_budget"]
        assert eb["total_executions"] == 100
        assert eb["actual_failures"] == 0
        assert eb["exhausted"] is False
        assert eb["budget_remaining_percent"] == 100.0
