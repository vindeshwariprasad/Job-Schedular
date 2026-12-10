"""Extended tests for admin DLQ API endpoints: queue details, pagination, filtering, stats with data."""

import json
from unittest.mock import patch

import pytest
from db.base import Base
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.user import User
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tests.conftest import FakeRedis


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
def test_redis():
    return FakeRedis()


@pytest.fixture
def client(test_db):
    from unittest.mock import patch

    from db.session import get_db
    from main import app

    from tests.async_test_helpers import SyncToAsyncSessionWrapper

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(test_db)

    app.dependency_overrides[get_db] = override_get_db
    # Provide a FakeRedis so RateLimitMiddleware works without a live Redis
    with patch("main.redis_client", FakeRedis()):
        c = TestClient(app)
        yield c
    app.dependency_overrides.clear()


def _register(client, username="dlquser", email="dlq@example.com"):
    resp = client.post("/api/v1/auth/register", json={
        "username": username,
        "email": email,
        "password": "TestPass1",
    })
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _register_admin(client, username="dlqadmin", email="dlqadmin@example.com"):
    """Register a user and override get_current_user to return an ADMIN mock."""
    from unittest.mock import MagicMock

    from auth import get_current_user
    from db.models.user import User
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


class TestQueueDetails:

    def test_returns_all_queues(self, client, test_redis):
        headers = _register_admin(client)
        with patch("api.admin_dlq.redis_client", test_redis):
            resp = client.get("/api/v1/admin/dlq/queues/details", headers=headers)

        assert resp.status_code == 200
        data = resp.json()
        assert "ready_high" in data
        assert "ready_medium" in data
        assert "ready_low" in data
        assert "processing" in data
        assert "failed" in data

    def test_returns_queue_counts(self, client, test_redis):
        headers = _register_admin(client)
        test_redis.lpush("queue:ready:medium", json.dumps({"execution_id": "e1", "job_id": 1}))
        test_redis.lpush("queue:ready:medium", json.dumps({"execution_id": "e2", "job_id": 2}))
        test_redis.lpush("queue:processing", json.dumps({"execution_id": "e3", "job_id": 1}))

        with patch("api.admin_dlq.redis_client", test_redis):
            resp = client.get("/api/v1/admin/dlq/queues/details", headers=headers)

        data = resp.json()
        assert data["ready_medium"]["count"] == 2
        assert data["processing"]["count"] == 1
        assert data["failed"]["count"] == 0

    def test_returns_parsed_items(self, client, test_redis):
        headers = _register_admin(client)
        test_redis.lpush("queue:ready:medium", json.dumps({"execution_id": "e1", "job_id": 1}))

        with patch("api.admin_dlq.redis_client", test_redis):
            resp = client.get("/api/v1/admin/dlq/queues/details", headers=headers)

        items = resp.json()["ready_medium"]["items"]
        assert len(items) == 1
        assert items[0]["execution_id"] == "e1"

    def test_handles_unparseable_items(self, client, test_redis):
        headers = _register_admin(client)
        test_redis.lpush("queue:ready:medium", "not-json")

        with patch("api.admin_dlq.redis_client", test_redis):
            resp = client.get("/api/v1/admin/dlq/queues/details", headers=headers)

        items = resp.json()["ready_medium"]["items"]
        assert len(items) == 1
        assert "raw" in items[0]


class TestQueueStats:

    def test_returns_queue_sizes(self, client, test_redis):
        headers = _register_admin(client)
        test_redis.lpush("queue:ready:medium", "a")
        test_redis.lpush("queue:failed", "b", "c")

        with patch("api.admin_dlq.redis_client", test_redis):
            resp = client.get("/api/v1/admin/dlq/queues", headers=headers)

        data = resp.json()
        assert data["ready"] == 1
        assert data["ready_high"] == 0
        assert data["ready_medium"] == 1
        assert data["ready_low"] == 0
        assert data["processing"] == 0
        assert data["failed"] == 2

    def test_requires_auth(self, client):
        resp = client.get("/api/v1/admin/dlq/queues")
        assert resp.status_code in (401, 403)


class TestDLQListPagination:

    def _seed(self, test_db, n=5):
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="PagJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()
        for i in range(n):
            test_db.add(DeadLetterJob(job_id=job.id, execution_id=f"dlq-page-{i}", payload={}, error=f"E{i}"))
        test_db.commit()

    def test_cursor_walk_forward(self, client, test_db):
        headers = _register(client)
        self._seed(test_db)

        first = client.get("/api/v1/admin/dlq/", params={"size": 2}, headers=headers).json()
        assert [i["execution_id"] for i in first["items"]] == ["dlq-page-4", "dlq-page-3"]  # newest first
        assert first["has_more"] is True
        assert first["prev_cursor"] is None
        assert "total" not in first and "page" not in first

        second = client.get("/api/v1/admin/dlq/", params={"size": 2, "cursor": first["next_cursor"]},
                            headers=headers).json()
        assert [i["execution_id"] for i in second["items"]] == ["dlq-page-2", "dlq-page-1"]
        assert second["prev_cursor"] is not None

        third = client.get("/api/v1/admin/dlq/", params={"size": 2, "cursor": second["next_cursor"]},
                           headers=headers).json()
        assert [i["execution_id"] for i in third["items"]] == ["dlq-page-0"]
        assert third["has_more"] is False
        assert third["next_cursor"] is None

    def test_cursor_walk_back(self, client, test_db):
        headers = _register(client)
        self._seed(test_db)
        first = client.get("/api/v1/admin/dlq/", params={"size": 2}, headers=headers).json()
        second = client.get("/api/v1/admin/dlq/", params={"size": 2, "cursor": first["next_cursor"]},
                            headers=headers).json()

        back = client.get("/api/v1/admin/dlq/",
                          params={"size": 2, "cursor": second["prev_cursor"], "direction": "prev"},
                          headers=headers).json()
        assert back["items"] == first["items"]
        assert back["prev_cursor"] is None  # back at the top
        assert back["has_more"] is True

    def test_empty_dlq(self, client):
        headers = _register(client)
        resp = client.get("/api/v1/admin/dlq/", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "next_cursor": None, "prev_cursor": None, "has_more": False}

    def test_executions_cursor_rejected_on_dlq(self, client, test_db):
        headers = _register(client)
        self._seed(test_db)
        user = test_db.query(User).first()
        job = test_db.query(Job).filter(Job.user_id == user.id).first()
        for i in range(3):
            test_db.add(Execution(job_id=job.id, execution_id=f"x-{i}", status=ExecutionStatus.SUCCESS, attempt=1))
        test_db.commit()
        exec_cursor = client.get("/api/v1/admin/dlq/executions", params={"size": 1},
                                 headers=headers).json()["next_cursor"]

        resp = client.get("/api/v1/admin/dlq/", params={"cursor": exec_cursor}, headers=headers)
        assert resp.status_code == 400
        assert resp.json()["detail"]["error_code"] == "INVALID_CURSOR"


class TestExecutionsFilter:

    def test_filter_by_status(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="FilterJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        # Add executions with different statuses
        for status, exec_id in [
            (ExecutionStatus.SUCCESS, "s1"),
            (ExecutionStatus.SUCCESS, "s2"),
            (ExecutionStatus.FAILED, "f1"),
            (ExecutionStatus.PENDING, "p1"),
        ]:
            ex = Execution(job_id=job.id, execution_id=exec_id, status=status, attempt=1)
            test_db.add(ex)
        test_db.commit()

        resp = client.get("/api/v1/admin/dlq/executions?status=SUCCESS", headers=headers)
        data = resp.json()
        assert sorted(i["execution_id"] for i in data["items"]) == ["s1", "s2"]
        assert data["has_more"] is False

    def test_no_filter_returns_all(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="AllJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        for i in range(3):
            ex = Execution(job_id=job.id, execution_id=f"all-{i}", status=ExecutionStatus.SUCCESS, attempt=1)
            test_db.add(ex)
        test_db.commit()

        resp = client.get("/api/v1/admin/dlq/executions", headers=headers)
        data = resp.json()
        assert len(data["items"]) == 3
        assert data["has_more"] is False

    def test_executions_pagination(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="PagExecJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        for i in range(10):
            ex = Execution(job_id=job.id, execution_id=f"pag-{i}", status=ExecutionStatus.SUCCESS, attempt=1)
            test_db.add(ex)
        test_db.commit()

        resp = client.get("/api/v1/admin/dlq/executions?size=3", headers=headers)
        data = resp.json()
        assert [i["execution_id"] for i in data["items"]] == ["pag-9", "pag-8", "pag-7"]
        assert data["has_more"] is True

        # Status filter keeps applying across pages
        seen = [i["execution_id"] for i in data["items"]]
        cursor = data["next_cursor"]
        while cursor:
            data = client.get("/api/v1/admin/dlq/executions", params={"size": 3, "cursor": cursor,
                                                                       "status": "SUCCESS"},
                              headers=headers).json()
            seen += [i["execution_id"] for i in data["items"]]
            cursor = data["next_cursor"]
        assert seen == [f"pag-{i}" for i in range(9, -1, -1)]


class TestDLQListPath:
    """The DLQ list must answer on both path forms WITHOUT a redirect.

    A redirect broke the DLQ page in the Docker deployment (nginx + browser
    followed it to the wrong host/port), so a 307 here is a regression.
    """

    @pytest.mark.parametrize("path", ["/api/v1/admin/dlq", "/api/v1/admin/dlq/"])
    def test_no_redirect_and_same_data(self, client, test_db, path):
        headers = _register(client, "slashuser", "slash@example.com")
        user = test_db.query(User).filter_by(username="slashuser").one()
        job = Job(user_id=user.id, name="SlashJob", task_type="math", payload={"expression": "1"})
        test_db.add(job)
        test_db.commit()
        test_db.add(DeadLetterJob(job_id=job.id, execution_id="slash-1", payload="{}", error="boom"))
        test_db.commit()

        r = client.get(path, headers=headers, follow_redirects=False)
        assert r.status_code == 200, f"{path} -> {r.status_code} {r.headers.get('location')}"
        assert [i["execution_id"] for i in r.json()["items"]] == ["slash-1"]


class TestExecutionPublicShape:
    def test_result_is_returned_and_internal_fields_are_not(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="ShapeJob", task_type="math", payload={"expression": "2+3"})
        test_db.add(job)
        test_db.commit()
        test_db.add(Execution(job_id=job.id, execution_id="shape-1", status=ExecutionStatus.RUNNING, attempt=1,
                              worker_id="prod-host-7:4242:abcd", lease_token="secret-lease",
                              result={"expression": "2+3", "result": 5}))
        test_db.commit()

        item = client.get("/api/v1/admin/dlq/executions", headers=headers).json()["items"][0]
        assert item["result"] == {"expression": "2+3", "result": 5}
        for internal in ("worker_id", "lease_token", "heartbeat_at"):
            assert internal not in item
        assert {"execution_id", "job_id", "status", "attempt", "trace_id", "started_at",
                "finished_at", "created_at", "error"} <= item.keys()

    def test_other_users_results_are_not_visible(self, client, test_db):
        _register(client, "owner1", "owner1@example.com")
        owner = test_db.query(User).filter_by(username="owner1").one()
        job = Job(user_id=owner.id, name="Private", task_type="math", payload={"expression": "1+1"})
        test_db.add(job)
        test_db.commit()
        test_db.add(Execution(job_id=job.id, execution_id="priv-1", status=ExecutionStatus.SUCCESS, attempt=1,
                              result={"secret": "owner-only"}))
        test_db.commit()

        other = _register(client, "other1", "other1@example.com")
        data = client.get("/api/v1/admin/dlq/executions", headers=other).json()
        assert data["items"] == []


class TestUserStatsWithData:

    def test_user_stats_with_executions(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="StatsJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        # Add executions
        import uuid
        for status in [ExecutionStatus.SUCCESS, ExecutionStatus.SUCCESS, ExecutionStatus.FAILED]:
            ex = Execution(
                job_id=job.id,
                execution_id=f"stats-{uuid.uuid4().hex[:12]}",
                status=status,
                attempt=1,
            )
            test_db.add(ex)

        # Add DLQ entry
        dlq = DeadLetterJob(job_id=job.id, execution_id="dlq-stats", payload={}, error="err")
        test_db.add(dlq)
        test_db.commit()

        resp = client.get("/api/v1/admin/dlq/user-stats", headers=headers)
        data = resp.json()
        assert data["total_executions"] == 3
        assert data["success"] == 2
        assert data["failed"] == 1
        assert data["dlq"] == 1
        assert data["dlq_jobs_affected"] == 1
        assert data["dlq_latest_failure"] is not None

    def test_dlq_figures_cover_whole_dlq_not_one_page(self, client, test_db):
        """The DLQ page shows these; they must not depend on which page is on screen."""
        from datetime import UTC, datetime, timedelta

        headers = _register(client)
        user = test_db.query(User).first()
        jobs = [Job(user_id=user.id, name=f"J{i}", task_type="api_call", payload={}) for i in range(4)]
        test_db.add_all(jobs)
        test_db.commit()
        latest = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        # 30 entries (more than one 20-row page) spread over 4 jobs; newest is on job 0.
        for i in range(30):
            test_db.add(DeadLetterJob(job_id=jobs[i % 4].id, execution_id=f"w-{i}", payload={}, error="e",
                                      failed_at=latest - timedelta(minutes=i)))
        # Another user's DLQ entries must not be counted.
        other = User(username="other", email="other@example.com", hashed_password="x")
        test_db.add(other)
        test_db.commit()
        other_job = Job(user_id=other.id, name="Other", task_type="api_call", payload={})
        test_db.add(other_job)
        test_db.commit()
        test_db.add(DeadLetterJob(job_id=other_job.id, execution_id="x", payload={}, error="e",
                                  failed_at=latest + timedelta(days=1)))
        test_db.commit()

        data = client.get("/api/v1/admin/dlq/user-stats", headers=headers).json()
        assert data["dlq"] == 30
        assert data["dlq_jobs_affected"] == 4
        assert data["dlq_latest_failure"].startswith("2026-06-01")  # not the other user's newer entry

    def test_empty_user_stats_include_dlq_figures(self, client):
        headers = _register(client)
        data = client.get("/api/v1/admin/dlq/user-stats", headers=headers).json()
        assert data == {"total_executions": 0, "success": 0, "failed": 0, "dlq": 0,
                        "dlq_jobs_affected": 0, "dlq_latest_failure": None}


class TestReplayOwnership:
    """Regression for an IDOR: any USER could replay any other user's DLQ entry."""

    def _seed_dlq_for(self, test_db, username, email):
        owner = User(username=username, email=email, hashed_password="x")
        test_db.add(owner)
        test_db.commit()
        job = Job(user_id=owner.id, name=f"{username}-job", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()
        exec_id = f"{username}-dead"
        test_db.add(Execution(job_id=job.id, execution_id=exec_id, status=ExecutionStatus.FAILED, attempt=3))
        test_db.add(DeadLetterJob(job_id=job.id, execution_id=exec_id, payload={}, error="boom"))
        test_db.commit()
        return job, exec_id

    def _replay(self, client, test_redis, exec_id, headers):
        with patch("services.dlq_service.redis_client", test_redis):
            return client.post(f"/api/v1/admin/dlq/{exec_id}/replay", headers=headers)

    def test_other_user_cannot_replay(self, client, test_db, test_redis):
        job, exec_id = self._seed_dlq_for(test_db, "victim", "victim@example.com")
        attacker = _register(client, "attacker", "attacker@example.com")

        resp = self._replay(client, test_redis, exec_id, attacker)

        assert resp.status_code == 404
        assert resp.json()["detail"]["error_code"] == "EXECUTION_NOT_FOUND"
        # Nothing happened to the victim's data
        assert test_db.query(DeadLetterJob).filter(DeadLetterJob.execution_id == exec_id).count() == 1
        assert test_db.query(Execution).filter(Execution.job_id == job.id,
                                               Execution.status == ExecutionStatus.PENDING).count() == 0
        assert all(test_redis.llen(q) == 0 for q in ("queue:ready:high", "queue:ready:medium", "queue:ready:low"))

    def test_other_users_entry_looks_like_a_missing_one(self, client, test_db, test_redis):
        _, exec_id = self._seed_dlq_for(test_db, "victim2", "victim2@example.com")
        attacker = _register(client, "attacker2", "attacker2@example.com")
        foreign = self._replay(client, test_redis, exec_id, attacker)
        missing = self._replay(client, test_redis, "does-not-exist", attacker)
        assert (foreign.status_code, foreign.json()) == (missing.status_code, missing.json())  # no existence oracle

    def test_owner_can_replay(self, client, test_db, test_redis):
        headers = _register(client, "owner", "owner@example.com")
        user = test_db.query(User).filter(User.username == "owner").one()
        job = Job(user_id=user.id, name="own", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()
        test_db.add(Execution(job_id=job.id, execution_id="own-dead", status=ExecutionStatus.FAILED, attempt=3))
        test_db.add(DeadLetterJob(job_id=job.id, execution_id="own-dead", payload={}, error="boom"))
        test_db.commit()

        resp = self._replay(client, test_redis, "own-dead", headers)

        assert resp.status_code == 200
        assert resp.json()["status"] == "replayed"

    def test_admin_can_replay_any_users_entry(self, client, test_db, test_redis):
        _, exec_id = self._seed_dlq_for(test_db, "someone", "someone@example.com")
        admin = _register_admin(client)

        resp = self._replay(client, test_redis, exec_id, admin)

        assert resp.status_code == 200
        assert resp.json()["status"] == "replayed"


class TestGlobalStats:

    def test_global_stats_returns_counts(self, client, test_db):
        headers = _register_admin(client)
        resp = client.get("/api/v1/admin/dlq/global-stats", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "total_executions" in data
        assert "success" in data
        assert "failed" in data
        assert "dlq" in data


class TestExecutionHistory:

    def test_returns_list(self, client):
        headers = _register(client)
        resp = client.get("/api/v1/admin/dlq/execution-history", headers=headers)
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_returns_grouped_by_date(self, client, test_db):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="HistJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        ex = Execution(job_id=job.id, execution_id="hist-1", status=ExecutionStatus.SUCCESS, attempt=1)
        test_db.add(ex)
        test_db.commit()

        resp = client.get("/api/v1/admin/dlq/execution-history", headers=headers)
        data = resp.json()
        if len(data) > 0:
            assert "date" in data[0]
            assert "total" in data[0]
            assert "success" in data[0]
            assert "failed" in data[0]


class TestReplayEndpoint:

    def test_replay_not_found(self, client, test_redis):
        headers = _register(client)
        with patch("api.admin_dlq.redis_client", test_redis), \
             patch("services.dlq_service.redis_client", test_redis):
            resp = client.post("/api/v1/admin/dlq/nonexistent-id/replay", headers=headers)
        assert resp.status_code == 404

    def test_replay_success(self, client, test_db, test_redis):
        headers = _register(client)
        user = test_db.query(User).first()
        job = Job(user_id=user.id, name="ReplayJob", task_type="api_call", payload={})
        test_db.add(job)
        test_db.commit()

        dlq = DeadLetterJob(
            job_id=job.id,
            execution_id="replay-exec-001",
            payload={"job_id": job.id},
            error="failed",
        )
        test_db.add(dlq)
        test_db.commit()

        with patch("api.admin_dlq.redis_client", test_redis), \
             patch("services.dlq_service.redis_client", test_redis):
            resp = client.post("/api/v1/admin/dlq/replay-exec-001/replay", headers=headers)

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "replayed"
        assert data["old_execution_id"] == "replay-exec-001"

    def test_replay_requires_auth(self, client):
        resp = client.post("/api/v1/admin/dlq/some-id/replay")
        assert resp.status_code in (401, 403)
