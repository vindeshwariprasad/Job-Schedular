"""Gunicorn config for the production API (gunicorn + uvicorn workers).

Why gunicorn instead of ``uvicorn --workers N``: Prometheus multiprocess
mode needs a hook when a worker process dies (``mark_process_dead``) so its
live gauges (e.g. db_pool_in_use) stop being counted. Gunicorn provides
``child_exit``; uvicorn's process manager does not.

Usage: gunicorn -c gunicorn_conf.py main:app
"""

import os
import shutil

from prometheus_client import multiprocess

bind = os.getenv("BIND", "0.0.0.0:8000")
workers = int(os.getenv("WEB_CONCURRENCY", "2"))
worker_class = "uvicorn_worker.UvicornWorker"
# Requests finish within this window on SIGTERM (matches stop_grace_period).
graceful_timeout = int(os.getenv("GRACEFUL_TIMEOUT", "30"))
timeout = int(os.getenv("WORKER_TIMEOUT", "60"))
keepalive = 5
# Restart workers periodically to bound memory growth; jitter avoids all
# workers restarting at once.
max_requests = int(os.getenv("MAX_REQUESTS", "10000"))
max_requests_jitter = int(os.getenv("MAX_REQUESTS_JITTER", "1000"))
accesslog = None  # the app logs requests itself (structured JSON)


def on_starting(server) -> None:
    """Start every boot with an empty metrics directory.

    Files left by a previous container run belong to dead PIDs and would
    otherwise be summed into counters forever.
    """
    path = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    if not path:
        return
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)


def child_exit(server, worker) -> None:
    """Drop a dead worker's live gauges from the aggregated /metrics."""
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        multiprocess.mark_process_dead(worker.pid)
