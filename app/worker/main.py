import os

# Must run before anything imports db.session: it labels this process's pool
# metrics and selects worker-sized pool defaults (MAX_WORKERS + 2).
os.environ.setdefault("SERVICE_NAME", "worker")

from db.session import record_connection_budget_sync  # noqa: E402
from prometheus_client import start_http_server  # noqa: E402
from queues.redis_client import redis_client  # noqa: E402
from worker.worker import worker_loop  # noqa: E402

METRICS_PORT = int(os.getenv("METRICS_PORT", "9101"))

if __name__ == "__main__":
    start_http_server(METRICS_PORT)
    record_connection_budget_sync()
    worker_loop(redis_client)
