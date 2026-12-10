"""Multiprocess Prometheus metrics: /metrics aggregation and gunicorn hooks.

Production runs the API as several gunicorn worker processes. These tests
spawn real child processes that write metrics into PROMETHEUS_MULTIPROC_DIR
and check that the API's /metrics payload sums them, and that a dead
process's live gauges disappear after gunicorn's child_exit hook runs.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]

CHILD = """
import os, sys
from prometheus_client import Counter, Gauge
c = Counter("mp_test_requests_total", "test counter")
g = Gauge("mp_test_in_use", "test gauge", multiprocess_mode="livesum")
c.inc(int(sys.argv[1]))
g.set(int(sys.argv[2]))
print(os.getpid())
"""


def _run_child(mp_dir: Path, inc: int, gauge: int) -> int:
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(mp_dir)}
    out = subprocess.run(
        [sys.executable, "-c", CHILD, str(inc), str(gauge)],
        env=env, capture_output=True, text=True, check=True, timeout=60,
    )
    return int(out.stdout.strip())


@pytest.fixture
def mp_dir(tmp_path, monkeypatch):
    d = tmp_path / "prom"
    d.mkdir()
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(d))
    return d


def _sample(payload: str, name: str) -> float | None:
    for line in payload.splitlines():
        if line.startswith(name + " ") or line.startswith(name + "{"):
            return float(line.rsplit(" ", 1)[1])
    return None


class TestMetricsEndpointAggregation:
    def test_single_process_mode_uses_default_registry(self, monkeypatch):
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        from main import _metrics_payload

        payload = _metrics_payload().decode()
        assert "db_pool_checkout_wait_seconds" in payload  # defined in db.pool
        assert "python_info" in payload  # default registry collectors

    def test_multiprocess_mode_sums_all_processes(self, mp_dir):
        from main import _metrics_payload

        _run_child(mp_dir, inc=3, gauge=2)
        _run_child(mp_dir, inc=4, gauge=5)

        payload = _metrics_payload().decode()
        assert _sample(payload, "mp_test_requests_total") == 7
        assert "python_info" not in payload  # only file-backed, cross-process metrics

    def test_dead_process_live_gauge_dropped_after_child_exit(self, mp_dir):
        import gunicorn_conf
        from main import _metrics_payload

        pid_a = _run_child(mp_dir, inc=1, gauge=2)
        _run_child(mp_dir, inc=1, gauge=5)
        assert _sample(_metrics_payload().decode(), "mp_test_in_use") == 7

        gunicorn_conf.child_exit(server=None, worker=type("W", (), {"pid": pid_a})())

        payload = _metrics_payload().decode()
        assert _sample(payload, "mp_test_in_use") == 5  # livesum excludes dead pid
        assert _sample(payload, "mp_test_requests_total") == 2  # counters keep history

    def test_metrics_endpoint_serves_aggregated_payload(self, mp_dir):
        from unittest.mock import patch

        from fastapi.testclient import TestClient
        from main import app

        from tests.conftest import FakeRedis

        _run_child(mp_dir, inc=9, gauge=0)
        with patch("main.redis_client", FakeRedis()):
            resp = TestClient(app).get("/metrics")
        assert resp.status_code == 200
        assert _sample(resp.text, "mp_test_requests_total") == 9


class TestGunicornHooks:
    def test_config_values(self, monkeypatch):
        import importlib

        import gunicorn_conf

        monkeypatch.setenv("WEB_CONCURRENCY", "4")
        conf = importlib.reload(gunicorn_conf)
        assert conf.workers == 4
        assert conf.worker_class == "uvicorn_worker.UvicornWorker"
        assert conf.bind == "0.0.0.0:8000"
        monkeypatch.delenv("WEB_CONCURRENCY")
        importlib.reload(gunicorn_conf)

    def test_on_starting_clears_stale_files(self, mp_dir):
        import gunicorn_conf

        stale = mp_dir / "counter_12345.db"
        stale.write_bytes(b"old")
        gunicorn_conf.on_starting(server=None)
        assert mp_dir.exists()
        assert list(mp_dir.iterdir()) == []

    def test_on_starting_creates_missing_dir(self, tmp_path, monkeypatch):
        import gunicorn_conf

        target = tmp_path / "does" / "not" / "exist"
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(target))
        gunicorn_conf.on_starting(server=None)
        assert target.is_dir()

    def test_hooks_are_noops_without_multiproc_dir(self, monkeypatch):
        import gunicorn_conf

        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        gunicorn_conf.on_starting(server=None)
        gunicorn_conf.child_exit(server=None, worker=type("W", (), {"pid": 1})())


def test_app_dir_on_path():
    # gunicorn_conf lives next to main.py (copied to /app in the image)
    assert (APP_DIR / "gunicorn_conf.py").is_file()
