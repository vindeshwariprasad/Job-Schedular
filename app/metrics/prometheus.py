from prometheus_client import Counter, Gauge, Histogram

# -----------------------------
# Counters
# -----------------------------
job_executions_total = Counter(
    "job_executions_total",
    "Total number of job executions started",
)

job_success_total = Counter(
    "job_success_total",
    "Total number of successful job executions",
)

job_failure_total = Counter(
    "job_failure_total",
    "Total number of failed job executions",
)

job_retry_total = Counter(
    "job_retry_total",
    "Total number of job retries",
)

job_dlq_total = Counter(
    "job_dlq_total",
    "Total number of jobs sent to DLQ",
)

# -----------------------------
# Gauges
# -----------------------------
queue_ready_size = Gauge(
    "queue_ready_size",
    "Total number of jobs across all ready queues (backward compat)",
)

queue_ready_priority_size = Gauge(
    "queue_ready_priority_size",
    "Number of jobs in ready queue per priority level",
    ["priority"],
)

queue_processing_size = Gauge(
    "queue_processing_size",
    "Number of jobs in processing queue",
)

queue_delayed_size = Gauge(
    "queue_delayed_size",
    "Jobs waiting in the delayed queues (retry backoff, circuit cooldown, rate limit)",
)

delayed_promoted_total = Counter(
    "delayed_promoted_total",
    "Delayed jobs moved to a ready queue once due",
)

queue_failed_size = Gauge(
    "queue_failed_size",
    "Number of jobs in failed queue",
)

running_executions = Gauge(
    "running_executions",
    "Currently running job executions",
)

worker_heartbeat_active = Gauge(
    "worker_heartbeat_active",
    "Running executions this worker is currently heartbeating",
)

worker_heartbeat_failures_total = Counter(
    "worker_heartbeat_failures_total",
    "Heartbeat writes that failed (the heartbeat thread keeps running)",
)

worker_stale_results_total = Counter(
    "worker_stale_results_total",
    "Results discarded because the worker's lease was lost (job recovered elsewhere)",
    ["outcome"],  # success | failure
)

worker_loop_errors_total = Counter(
    "worker_loop_errors_total",
    "Errors in the worker polling loop (loop backs off and keeps running)",
    ["kind"],  # redis | unexpected
)

# -----------------------------
# Histogram
# -----------------------------
job_execution_duration = Histogram(
    "job_execution_duration_seconds",
    "Job execution duration in seconds",
    buckets=(0.1, 0.5, 1, 2, 5, 10, 30),
)

# -----------------------------
# Infrastructure Health
# -----------------------------
redis_up = Gauge(
    "redis_up",
    "Whether Redis is reachable (1 = up, 0 = down)",
)

auth_redis_failures_total = Counter(
    "auth_redis_failures_total",
    "Auth rate-limit checks that failed due to Redis unavailability",
)

# -----------------------------
# Scheduler Leader Election
# -----------------------------
scheduler_is_leader = Gauge(
    "scheduler_is_leader",
    "Whether this scheduler instance is the active leader (1 = leader, 0 = standby)",
)

scheduler_cycles_throttled_total = Counter(
    "scheduler_cycles_throttled_total",
    "Leader cycles where backpressure held back new executions (maintenance still ran)",
)

api_rate_limit_fail_open_total = Counter(
    "api_rate_limit_fail_open_total",
    "Read requests served without rate limiting because Redis was unavailable",
)

retention_deleted_total = Counter(
    "retention_deleted_total",
    "Rows deleted by the retention job",
    ["table"],  # executions | execution_events | dead_letter_jobs
)

outbound_blocked_total = Counter(
    "outbound_blocked_total",
    "Outbound requests refused because the destination is private/internal (SSRF guard)",
    ["source", "reason"],  # source: job | webhook
)

watchdog_recovered_total = Counter(
    "watchdog_recovered_total",
    "RUNNING executions whose worker stopped heartbeating, by outcome",
    ["outcome"],  # requeued | dlq
)

scheduler_loop_errors_total = Counter(
    "scheduler_loop_errors_total",
    "Redis/infrastructure errors in the scheduler loop (scheduler keeps running)",
    ["stage"],  # acquire | renew | backpressure | release
)

# -----------------------------
# Circuit Breaker
# -----------------------------
circuit_breaker_state = Gauge(
    "circuit_breaker_state",
    "Circuit breaker state per endpoint (0=CLOSED, 1=OPEN, 2=HALF_OPEN)",
    ["endpoint"],
)

circuit_breaker_trips_total = Counter(
    "circuit_breaker_trips_total",
    "Total number of times a circuit breaker has tripped open",
)

circuit_breaker_rejections_total = Counter(
    "circuit_breaker_rejections_total",
    "Total number of requests rejected by an open circuit breaker",
)

# -----------------------------
# API Rate Limiting
# -----------------------------
api_rate_limit_rejections_total = Counter(
    "api_rate_limit_rejections_total",
    "API requests rejected by per-user/IP rate limiting (429)",
)

api_rate_limit_redis_failures_total = Counter(
    "api_rate_limit_redis_failures_total",
    "API rate limit checks that failed due to Redis unavailability (503)",
)

# -----------------------------
# Backpressure
# -----------------------------
scheduler_backpressure_active = Gauge(
    "scheduler_backpressure_active",
    "Whether scheduler backpressure is active (1 = throttled, 0 = normal)",
)

# -----------------------------
# SLI: Schedule Timeliness
# -----------------------------
sli_schedule_delay_seconds = Histogram(
    "sli_schedule_delay_seconds",
    "Delay between scheduled time and actual execution creation (seconds)",
    buckets=(0.5, 1, 2, 5, 10, 15, 30, 60, 120),
)

# -----------------------------
# Synthetic Canary
# -----------------------------
canary_success_total = Counter(
    "canary_success_total",
    "Total number of successful canary executions",
)

canary_failure_total = Counter(
    "canary_failure_total",
    "Total number of failed canary executions",
)

canary_latency_seconds = Histogram(
    "canary_latency_seconds",
    "End-to-end canary pipeline latency in seconds",
    buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60),
)

canary_healthy = Gauge(
    "canary_healthy",
    "Whether the canary pipeline is healthy (1 = healthy, 0 = unhealthy)",
)
# Default to healthy on startup (optimistic)
canary_healthy.set(1)
