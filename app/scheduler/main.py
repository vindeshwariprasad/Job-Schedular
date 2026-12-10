import os

# Must run before anything imports db.session: it labels this process's pool
# metrics and selects scheduler-sized pool defaults.
os.environ.setdefault("SERVICE_NAME", "scheduler")

from db.session import record_connection_budget_sync  # noqa: E402
from prometheus_client import start_http_server  # noqa: E402
from scheduler.runner import start_scheduler  # noqa: E402

# Leader status, backpressure, schedule-delay SLI and pool metrics were
# previously recorded but never exposed; the worker uses 9101.
METRICS_PORT = int(os.getenv("METRICS_PORT", "9102"))

if __name__ == "__main__":
    start_http_server(METRICS_PORT)
    record_connection_budget_sync()
    start_scheduler()
