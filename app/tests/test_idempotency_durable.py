"""Idempotency-Key survives losing Redis.

Before: the key lived only in Redis. If Redis restarted without persistence
(or was down, where the code fails open), a client retrying POST /jobs with
the same key created a DUPLICATE job. Now the key is also stored on the job
row under a unique (user_id, idempotency_key) index, so Postgres guarantees
"same key -> same job".
"""

from unittest.mock import patch

import pytest
from db.base import Base
from db.models.job import Job
from db.session import get_db
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tests.async_test_helpers import SyncToAsyncSessionWrapper
from tests.conftest import FakeRedis

BODY = {"name": "nightly", "task_type": "math", "payload": {"expression": "2+3"}}


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def env(db):
    """TestClient plus a swappable Redis (to simulate a restart that loses data)."""
    from main import app

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(db)

    app.dependency_overrides[get_db] = override_get_db
    state = {"redis": FakeRedis()}
    with patch("main.redis_client", FakeRedis()), \
         patch("api.jobs.redis_client", new_callable=lambda: _Proxy(state)):
        client = TestClient(app)
        yield client, state, db
    app.dependency_overrides.clear()


class _Proxy:
    """Forwards to whatever Redis is current, so a test can 'restart' it."""

    def __init__(self, state):
        self._state = state

    def __getattr__(self, name):
        return getattr(self._state["redis"], name)


def headers(client, name="idem"):
    r = client.post("/api/v1/auth/register", json={"username": name, "email": f"{name}@example.com",
                                                   "password": "Idempot123"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def create(client, h, key, body=BODY):
    return client.post("/api/v1/jobs", json=body, headers={**h, "Idempotency-Key": key})


def test_same_key_returns_the_same_job(env):
    client, _, db = env
    h = headers(client)
    a, b = create(client, h, "key-1"), create(client, h, "key-1")
    assert a.status_code == b.status_code == 200
    assert a.json()["id"] == b.json()["id"]
    assert db.query(Job).count() == 1


def test_redis_restart_without_data_does_not_create_a_duplicate(env):
    client, state, db = env
    h = headers(client)
    first = create(client, h, "key-2").json()["id"]

    state["redis"] = FakeRedis()  # Redis restarted and lost every key
    again = create(client, h, "key-2")

    assert again.status_code == 200 and again.json()["id"] == first
    assert db.query(Job).count() == 1
    assert state["redis"].get(f"idempotency:{1}:key-2") or any(  # fast path refilled
        "key-2" in k for k in state["redis"]._strings)


def test_redis_down_does_not_create_a_duplicate(env):
    client, state, db = env
    h = headers(client)
    first = create(client, h, "key-3").json()["id"]

    class DownRedis:
        def __getattr__(self, name):
            raise ConnectionError("redis down")

    state["redis"] = DownRedis()
    again = create(client, h, "key-3")
    assert again.status_code == 200 and again.json()["id"] == first
    assert db.query(Job).count() == 1


def test_same_key_with_a_different_body_is_rejected_even_after_redis_loss(env):
    client, state, _ = env
    h = headers(client)
    create(client, h, "key-4")
    state["redis"] = FakeRedis()
    r = create(client, h, "key-4", {**BODY, "name": "something else"})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"


def test_keys_are_per_user(env):
    client, _, db = env
    h1, h2 = headers(client, "u_one"), headers(client, "u_two")
    a, b = create(client, h1, "shared-key"), create(client, h2, "shared-key")
    assert a.json()["id"] != b.json()["id"]
    assert db.query(Job).count() == 2


def test_requests_without_a_key_are_unaffected(env):
    client, _, db = env
    h = headers(client)
    client.post("/api/v1/jobs", json=BODY, headers=h)
    client.post("/api/v1/jobs", json=BODY, headers=h)
    assert db.query(Job).count() == 2
    assert all(j.idempotency_key is None for j in db.query(Job))
