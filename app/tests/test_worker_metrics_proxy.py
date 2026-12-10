"""/api/v1/worker/metrics: the dashboard's proxy to the worker's Prometheus metrics.

Bug fixed here: in Docker the proxy pointed at localhost:9101 (the API
container itself), so every call failed with a 500 after ~3s and a logged
traceback; the dashboard polled it every 5s and kept dropping back to its
loading skeleton. The endpoint was also reachable without logging in.
"""

from unittest.mock import patch

import httpx
import pytest
from db.session import get_db

from tests.async_test_helpers import SyncToAsyncSessionWrapper
from tests.conftest import FakeRedis

WORKER_TEXT = "# HELP job_executions_total x\njob_executions_total 7.0\n"


@pytest.fixture
async def api(db):
    from main import app

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(db)

    app.dependency_overrides[get_db] = override_get_db
    with patch("main.redis_client", FakeRedis()):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post("/api/v1/auth/register", json={
                "username": "metricsuser", "email": "metrics@example.com", "password": "Metrics123"})
            client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
            yield client
    app.dependency_overrides.clear()


def worker_returning(handler):
    """Patch the proxy's outgoing client so 'the worker' answers via `handler`."""
    real = httpx.AsyncClient
    seen = {}

    def factory(*args, **kwargs):
        seen.update(kwargs)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    return patch("api.metrics.httpx.AsyncClient", side_effect=factory), seen


async def test_requires_login(api):
    r = await api.get("/api/v1/worker/metrics", headers={"Authorization": ""})
    assert r.status_code == 401


async def test_passes_worker_metrics_through(api):
    patcher, seen = worker_returning(lambda req: httpx.Response(200, text=WORKER_TEXT))
    with patcher:
        r = await api.get("/api/v1/worker/metrics")
    assert r.status_code == 200
    assert "job_executions_total 7.0" in r.text
    assert seen["timeout"] == 2.0  # fails fast instead of hanging the dashboard


@pytest.mark.parametrize("handler", [
    pytest.param(lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused")), id="worker down"),
    pytest.param(lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), id="worker too slow"),
    pytest.param(lambda req: httpx.Response(500, text="boom"), id="worker error"),
])
async def test_unreachable_worker_is_a_clean_503_not_a_500(api, handler):
    patcher, _ = worker_returning(handler)
    with patcher, patch("api.metrics.logger") as log:
        r = await api.get("/api/v1/worker/metrics")
    assert r.status_code == 503
    assert r.json()["detail"]["error_code"] == "WORKER_METRICS_UNAVAILABLE"
    # One warning line per failed poll, never an error/stack trace.
    log.warning.assert_called_once()
    log.error.assert_not_called()
    log.exception.assert_not_called()


def test_compose_points_the_api_at_the_worker_service():
    """In Docker, localhost is the API container itself: the URL must name the worker."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        assert "WORKER_METRICS_URL: http://worker:9101" in (root / name).read_text(encoding="utf-8"), name
