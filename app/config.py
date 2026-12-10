import os

MAX_RETRIES: int = int(os.getenv("MAX_RETRIES", 3))
VISIBILITY_TIMEOUT: int = int(os.getenv("VISIBILITY_TIMEOUT", 30))
WORKER_POLL_TIMEOUT: int = int(os.getenv("WORKER_POLL_TIMEOUT", 5))
RATE_LIMIT_WINDOW: int = int(os.getenv("RATE_LIMIT_WINDOW", 60))
BASE_RETRY_DELAY: int = int(os.getenv("BASE_RETRY_DELAY", 2))
JOB_EXECUTION_TIMEOUT: int = int(os.getenv("JOB_EXECUTION_TIMEOUT", 120))
MAX_WORKERS: int = int(os.getenv("MAX_WORKERS", 10))

# Circuit breaker
CIRCUIT_FAILURE_THRESHOLD: int = int(os.getenv("CIRCUIT_FAILURE_THRESHOLD", 5))
CIRCUIT_COOLDOWN_SECONDS: int = int(os.getenv("CIRCUIT_COOLDOWN_SECONDS", 30))
CIRCUIT_STATE_TTL: int = int(os.getenv("CIRCUIT_STATE_TTL", 3600))
CIRCUIT_MAX_OPEN_RETRIES: int = int(os.getenv("CIRCUIT_MAX_OPEN_RETRIES", 10))

# Backpressure
BACKPRESSURE_WARN_THRESHOLD: int = int(os.getenv("BACKPRESSURE_WARN_THRESHOLD", 1000))
BACKPRESSURE_CRITICAL_THRESHOLD: int = int(os.getenv("BACKPRESSURE_CRITICAL_THRESHOLD", 5000))

# API rate limiting (per-user, sliding window)
API_RATE_LIMIT: int = int(os.getenv("API_RATE_LIMIT", 100))
API_RATE_WINDOW: int = int(os.getenv("API_RATE_WINDOW", 60))

# Auth rate limiting (per-IP, sliding window)
AUTH_RATE_LIMIT: int = int(os.getenv("AUTH_RATE_LIMIT", 20))
AUTH_RATE_WINDOW: int = int(os.getenv("AUTH_RATE_WINDOW", 120))

# Reverse proxy trust (0 = direct connection, N = number of trusted proxies)
TRUSTED_PROXY_COUNT: int = int(os.getenv("TRUSTED_PROXY_COUNT", 0))

# SLI/SLO targets
SLO_SUCCESS_RATE_TARGET: float = float(os.getenv("SLO_SUCCESS_RATE_TARGET", 0.999))
SLO_LATENCY_P99_TARGET: float = float(os.getenv("SLO_LATENCY_P99_TARGET", 5.0))
SLO_TIMELINESS_TARGET: float = float(os.getenv("SLO_TIMELINESS_TARGET", 0.999))
SLO_TIMELINESS_THRESHOLD_SECONDS: float = float(os.getenv("SLO_TIMELINESS_THRESHOLD_SECONDS", 30.0))

# Synthetic canary jobs
CANARY_INTERVAL_SECONDS: int = int(os.getenv("CANARY_INTERVAL_SECONDS", 300))
CANARY_FAILURE_THRESHOLD: int = int(os.getenv("CANARY_FAILURE_THRESHOLD", 3))

# Webhooks
WEBHOOK_TIMEOUT: int = int(os.getenv("WEBHOOK_TIMEOUT", 10))
WEBHOOK_MAX_RETRIES: int = int(os.getenv("WEBHOOK_MAX_RETRIES", 5))
WEBHOOK_RATE_LIMIT_PER_MIN: int = int(os.getenv("WEBHOOK_RATE_LIMIT_PER_MIN", 30))
WEBHOOK_MAX_AGE_HOURS: int = int(os.getenv("WEBHOOK_MAX_AGE_HOURS", 6))

# Outbound HTTP (job api_call URLs and webhooks). Private/internal addresses
# are always blocked (SSRF). Comma-separated exceptions for deliberate
# internal targets: exact hostnames ("billing.svc") and/or CIDRs ("10.1.0.0/16").
# Empty by default.
OUTBOUND_ALLOWED_HOSTS: str = os.getenv("OUTBOUND_ALLOWED_HOSTS", "")

# Largest job result stored per execution (and sent in webhooks), in bytes.
# Bigger results are kept as a truncated preview.
RESULT_MAX_BYTES: int = int(os.getenv("RESULT_MAX_BYTES", 16384))

# Retention (run hourly by the scheduler leader). 0 disables a rule.
# Finished (SUCCESS/FAILED) executions and their events are deleted after
# EXECUTION_RETENTION_DAYS, except a job's latest finished execution
# (dependencies read it) and executions still referenced by the DLQ.
# DLQ entries are deleted after DLQ_RETENTION_DAYS.
EXECUTION_RETENTION_DAYS: int = max(0, int(os.getenv("EXECUTION_RETENTION_DAYS", 30)))
DLQ_RETENTION_DAYS: int = max(0, int(os.getenv("DLQ_RETENTION_DAYS", 90)))
RETENTION_INTERVAL: int = max(60, int(os.getenv("RETENTION_INTERVAL", 3600)))

# RBAC
ADMIN_EMAIL: str | None = os.getenv("ADMIN_EMAIL")

# Worker liveness: running jobs are heartbeated every HEARTBEAT_INTERVAL
# seconds; a RUNNING job whose heartbeat is older than HEARTBEAT_TIMEOUT is
# considered orphaned (its worker crashed or lost the database).
HEARTBEAT_INTERVAL: float = float(os.getenv("HEARTBEAT_INTERVAL", 10))
HEARTBEAT_TIMEOUT: float = float(os.getenv("HEARTBEAT_TIMEOUT", 30))
# How often the scheduler leader looks for orphaned RUNNING jobs.
WATCHDOG_INTERVAL: float = float(os.getenv("WATCHDOG_INTERVAL", 15))


def validate_heartbeat_config(
    interval: float = HEARTBEAT_INTERVAL, timeout: float = HEARTBEAT_TIMEOUT,
) -> None:
    """Fail fast on settings that would make healthy jobs look dead.

    The timeout must cover at least two missed heartbeats, so one slow
    database write doesn't get a running job recovered and run twice.
    """
    if interval <= 0:
        raise ValueError(f"HEARTBEAT_INTERVAL must be > 0, got {interval}")
    if timeout < 2 * interval:
        raise ValueError(
            f"HEARTBEAT_TIMEOUT ({timeout}s) must be at least 2x HEARTBEAT_INTERVAL ({interval}s)"
        )
