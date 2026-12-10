# Operations

How to deploy, upgrade, monitor and troubleshoot the Job Scheduler, plus
every setting. Architecture is in [DESIGN.md](../DESIGN.md); failure
behaviour in [FAILURES.md](FAILURES.md); capacity in [SCALING.md](SCALING.md).

---

## 1. What runs

| Service | Command | Port | Notes |
|---|---|---|---|
| `migrate` | `alembic upgrade head` | — | One-shot. Must exit 0 before anything else starts. |
| `api` | `gunicorn -c gunicorn_conf.py main:app` | 8000 (internal) | Stateless; `WEB_CONCURRENCY` processes; `/metrics` aggregated across processes. |
| `scheduler` | `python -m scheduler.main` | 9102 (metrics) | Run 1 or more; one is leader (Redis lock), the others are standbys. |
| `worker` | `python -m worker.main` | 9101 (metrics) | Run 1 or more; `MAX_WORKERS` threads each. |
| `frontend` | nginx | 80 → host 3000 | Serves the UI; proxies `/api`, `/ws`, `/health` to the API. |
| `postgres` | Postgres 16 | 5432 (internal) | Source of truth. |
| `redis` | Redis 7, `--appendonly yes` | 6379 (internal) | Queues, locks, rate limits, idempotency fast path. |

In `docker-compose.prod.yml` only the frontend publishes a port; everything
else is reachable only inside the Compose network.

---

## 2. First deployment

1. **Create `.env.prod`** next to `docker-compose.prod.yml` (git-ignored, never baked into images: see `.dockerignore`):
   ```bash
   POSTGRES_PASSWORD=<long random>
   DATABASE_URL=postgresql+asyncpg://postgres:<same password>@postgres:5432/job_scheduler
   REDIS_URL=redis://redis:6379/1
   JWT_SECRET_KEY=<python -c "import secrets; print(secrets.token_hex(32))">
   CORS_ORIGINS=https://your-domain.example
   ADMIN_EMAIL=you@your-domain.example     # this user is promoted to ADMIN at API start-up
   ```
   Other settings are optional (§10).
2. **Start the stack**, passing the same file for variable substitution (`${POSTGRES_PASSWORD}` in the Compose file):
   ```bash
   docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
   ```
   `make docker-prod` runs exactly this, and stops with a clear message if `.env.prod` is missing.
3. **Register** the account whose email is `ADMIN_EMAIL`, then **restart the API** (`docker compose ... restart api`). The promotion runs at start-up.
4. **Run the smoke test** (§5).
5. **Put TLS in front** (a load balancer or a reverse proxy terminating HTTPS). Tokens are bearer tokens: never serve the app over plain HTTP outside a laptop.

---

## 3. Deploying an update

```bash
git pull
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build
python scripts/smoke_test.py --base-url https://your-domain.example   # see §5
```

**What happens, in order**
1. Images are rebuilt.
2. `migrate` runs `alembic upgrade head` and exits. API, scheduler and worker wait for it (`service_completed_successfully`). **If a migration fails, no new code starts.**
3. Services are recreated:
   - **Workers** get SIGTERM and stop claiming. In-flight jobs finish and keep heartbeating, up to `stop_grace_period` (30 s). A job still running after that is killed. Its heartbeat stops, and the watchdog re-runs it within ~45 s, so nothing is lost.
   - **The scheduler** finishes its current cycle and releases its leader lock, so the new instance can take over at once. Its idle sleep can last up to 10 s, which is Docker's default stop timeout. If it is killed first, the lock simply expires after 30 s and scheduling resumes then. Nothing is lost either way.
   - **The API** restarts. With a single Compose host this means a few seconds of downtime; behind a load balancer with 2+ API replicas, update one at a time.
4. Run the smoke test.

**Why old and new code can overlap safely.** Migrations are additive (§4),
so during a rolling update old processes keep working against the new
schema.

**Rolling back**
1. Redeploy the previous image/commit. Additive migrations mean the old code runs against the new schema, so this is the normal rollback.
2. Downgrade the schema (`PYTHONPATH=app alembic -c alembic.ini downgrade -1`) only if a migration itself is the problem, and only **after** rolling back the code. Downgrades **drop** what the upgrade added. For example, downgrading `n4o5p6q7r8s9` deletes stored idempotency keys and resets every user's `token_version`, which makes already-revoked tokens valid again.

---

## 4. Database migrations

**Rules for writing one** (all existing migrations follow them):
- **Additive only:** new tables, nullable columns, or columns with a constant default (a metadata-only change in Postgres 11+). No renames or drops in the same release as the code change. Use *expand → migrate code → contract over two releases* instead.
- **Indexes `CONCURRENTLY`**, inside `with op.get_context().autocommit_block():` (`CREATE INDEX CONCURRENTLY` can't run in a transaction). This avoids locking writes on a big table.
- **Backfills separately,** in batches, not inside the migration.
- **Always write `downgrade()`**, and keep a single head.

**Check before merging** (against a throwaway database; it **destroys data** in `DATABASE_URL`):
```bash
make migrations-check   # one head, upgrade, drift check, downgrade -1, round trip to base and back
```
CI runs the same checks on every push.

**If `migrate` fails in a deploy:** nothing new started, and the old
containers stay down until fixed. Read `docker compose logs migrate`, fix
the migration (or roll back the commit), and deploy again. A failed
`CONCURRENTLY` build can leave an `INVALID` index. Find it with
`SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;`, drop it,
then re-run.

---

## 5. Smoke test

`scripts/smoke_test.py` proves the whole pipeline on a running deployment in
about a minute. It never calls an outside URL, and it always deletes its job,
even on failure.

```bash
SMOKE_USERNAME=smoke SMOKE_PASSWORD=... python scripts/smoke_test.py \
    --base-url https://your-domain.example --frontend-url https://your-domain.example
# add --register once, to create the smoke user on a fresh database
```

12 steps: health (Postgres + Redis) → frontend → login → create a math job
→ schedule it → scheduler + worker run it to SUCCESS → stored result is 5 →
timeline CREATED → STARTED → SUCCEEDED → metrics → DLQ list through the
frontend proxy → dashboard worker metrics through the proxy → cleanup.
Exit code 0 = all passed. Use a dedicated low-privilege smoke user; the
password and token are never printed.

---

## 6. Health and monitoring

**`/health`** (no auth) returns `200 {"status": "healthy", "postgres": "up",
"redis": "up", "canary": "healthy"}`, or `503` with `"status": "unhealthy"`
if Postgres or Redis is unreachable. Use it for load-balancer and container
health checks.

The **`canary`** field reports the scheduler → queue → worker pipeline. The
scheduler leader injects a synthetic job every `CANARY_INTERVAL_SECONDS`
(5 min) and the worker processes it; both record timestamps in the Redis
hash `canary:status`, so any API process can judge it:

| `canary` | Meaning |
|---|---|
| `healthy` | A canary completed within the last 3 intervals (15 min) |
| `pending` | Canaries are being injected; the pipeline last worked less than 15 min ago (or the first one is on its way) |
| `stale` | Nothing completed for 15 min: workers down or stuck, or no leader injecting |
| `failing` | The worker reported `CANARY_FAILURE_THRESHOLD` (3) consecutive failures |
| `disabled` | The `CANARY_ENABLED` flag is off |
| `unknown` | No canary recorded yet, or Redis is down |

The canary **doesn't change the HTTP status**. A load balancer should not
take healthy API instances out of service because the workers are down. Alert
on the field (or on §6.2's metric) instead. **Measured:** with the worker
stopped, `canary` went `stale` after 54 s (with a 20 s interval, so a 60 s
threshold) while `/health` stayed `200`, and returned to `healthy` 2 s after
the worker restarted.

**Scrape targets** (Prometheus is not bundled; point your own at these):

| Target | Metrics |
|---|---|
| `api:8000/metrics` | Rate limiting, Redis status, API DB pool; aggregated across gunicorn processes |
| `worker:9101/metrics` | Executions, queues, heartbeats, circuit breaker, canary, worker DB pool |
| `scheduler:9102/metrics` | Leader status, backpressure, watchdog, retention, scheduler DB pool |

Load the alert rules with `rule_files: ["monitoring/alerts.yml"]`.

**Logs** are JSON lines with `request_id`, `trace_id`, `execution_id` and
`job_id`. To follow one execution across API → scheduler → worker, filter
by its `trace_id`. Compose rotates container logs (10 MB × 3–5 files).

### 6.1 Alerts (`monitoring/alerts.yml`)

| Alert | Fires when | Severity | What it means | What to do |
|---|---|---|---|---|
| **DBPoolSaturated** | A pool is > 80% in use for 5 min | warning | The next spike will queue requests waiting for a connection | Look for slow queries or long transactions first (`pg_stat_activity`, ordered by `xact_start`). Raise `DB_POOL_SIZE` only if the load is real, and check the connection budget (DBConnectionBudgetExceeded) before you do. |
| **DBPoolCheckoutTimeouts** | Any checkout timed out in the last 5 min | **critical** | Requests or jobs **failed** because no connection was free for `DB_POOL_TIMEOUT` (30 s) | Check whether Postgres is slow or down, or a code path is holding connections (stuck transactions). Short term: scale out the affected service if the budget allows. Failed jobs retry; failed API calls returned errors to users. |
| **DBPoolSlowCheckout** | p95 wait for a connection > 100 ms for 10 min | warning | Latency is being added before queries even start | Same investigation as DBPoolSaturated; this usually fires before it. |
| **DBConnectionBudgetExceeded** | All pools together could open > 80% of Postgres' `max_connections`, for 15 min | warning | Scaling up further could exhaust Postgres connections, and then every service fails to connect | Don't add replicas. Lower `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` per service, or add PgBouncer ([SCALING.md](SCALING.md), Tier 1). Each worker process adds up to 17 connections. |

### 6.2 Other signals to watch

These have no shipped alert rule yet. The expressions are suggestions,
tuned to the default settings.

| Signal | Suggested condition | Meaning |
|---|---|---|
| `redis_up` (API) | `== 0` for 1 min | Redis down: writes and logins return 503; reads still work |
| `sum(scheduler_is_leader)` | `== 0` for 2 min | No leader: nothing is scheduled, retried or recovered |
| `increase(canary_success_total[15m])` (worker) | `== 0` | The canary (every 5 min) stopped completing: the scheduler → queue → worker pipeline is stuck |
| `scheduler_backpressure_active` | `== 1` for 10 min | Overloaded: new runs are held back (recovery keeps running) |
| `queue_ready_size` | growing for 15 min | Workers can't keep up, or are down |
| `increase(job_dlq_total[1h])` | above your normal rate | Jobs failing permanently: check their error and target |
| `increase(worker_loop_errors_total{kind="database"}[5m])` | `> 0` | Workers can't reach Postgres and are backing off |
| `increase(watchdog_recovered_total[15m])` | `> 0` repeatedly | Workers are crashing mid-job (OOM? poison job?) |
| `circuit_breaker_state` | `== 1` (OPEN) for 10 min | A target host keeps failing; its jobs wait, then go to the DLQ |
| `increase(outbound_blocked_total[1h])` | `> 0` | Someone targeted a private/internal address (SSRF attempt or misconfiguration) |
| `increase(api_rate_limit_fail_open_total[5m])` | `> 0` | Reads served without rate limiting because Redis is down |
| `increase(retention_deleted_total[1d])` | `== 0` while executions keep arriving | Retention isn't running (no leader, or failing; see `scheduler_loop_errors_total{stage="retention"}`) |
| `histogram_quantile(0.99, sli_schedule_delay_seconds)` | `> 30` s | Runs start late: the timeliness SLO is at risk |

---

## 7. Incident runbook

**Redis is down**
- **Impact:** reads keep working; writes, login and register return 503. Nothing new is scheduled. Running jobs finish and record their results.
- **Do:** restore Redis. The workers and the leader recover by themselves (backoff up to 30 s).
- **If it came back empty:** orphan recovery re-queues PENDING executions within ~1 min, and idempotency keys survive in Postgres. Rate-limit windows and circuit state restart from zero.

**Postgres is down**
- **Impact:** the API returns errors, and workers pause claiming (one "Database unreachable; pausing job claims" log line, then backoff).
- **Do:** restore Postgres. Workers resume after their current backoff (≤ 30 s). Jobs caught mid-flight are recovered by the watchdog.
- **Check afterwards:** `watchdog_recovered_total`, and the smoke test.

**Queue backlog / backpressure**
- **Do:** check that workers are alive (`worker_heartbeat_active`, their logs).
- **If they are alive but saturated:** add worker processes, keeping the connection budget in mind (§6.1).
- **Expect:** while backpressure is active, due schedules wait; they run once the queue drains below WARN (1,000).

**DLQ growing**
- **Do:** open the DLQ page or `GET /admin/dlq` and group by error. Typical causes are a target host that is down (the circuit breaker will be OPEN) or a bad payload.
- **Replay:** fix the cause first, then replay. Replay is idempotent per entry.
- **Note:** DLQ entries are deleted after `DLQ_RETENTION_DAYS` (90).

**Worker crashes or OOMs**
- **Impact:** jobs are recovered automatically (~45 s with the defaults). A job that kills its worker every time ends in the DLQ after `MAX_RETRIES`.
- **Do:** find it via the RECOVERED events in its timeline.

**No scheduler leader**
- **Do:** check scheduler logs and Redis. A standby takes over within 30 s of the leader dying. If every scheduler is down, start one.

**A token was stolen / an account is compromised**
- **One user:** an admin calls `POST /api/v1/admin/users/{id}/revoke-tokens` (audited). Every token of that user stops working at once, on HTTP and WebSocket. Then reset the password.
- **Everyone** (the signing key leaked): rotate `JWT_SECRET_KEY` and restart the API. Every token becomes invalid and every user must log in again.

**Jobs fail with `blocked_destination`**
- **Cause:** the job's URL resolves to a private/internal address. This is the SSRF guard working.
- **If the internal target is intended:** add its hostname or CIDR to `OUTBOUND_ALLOWED_HOSTS` and restart the worker and scheduler.

---

## 8. Routine tasks

**Backups.** Not automated by this repository. At minimum, take a nightly
`pg_dump` and test a restore:
```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U postgres -Fc job_scheduler > backup-$(date +%F).dump
# restore into an empty database:
pg_restore -U postgres -d job_scheduler --clean backup-YYYY-MM-DD.dump
```
A managed Postgres with point-in-time recovery is better ([SCALING.md](SCALING.md)).
Redis needs no backup: Postgres is the source of truth, and the queues are
rebuilt from it after a Redis loss.

**Retention.** Automatic, hourly on the scheduler leader:
- finished executions (and their events) are deleted after 30 days;
- DLQ entries are deleted after 90 days;
- each job's latest finished run is always kept, and so is any run still referenced by the DLQ.

Change the windows with `EXECUTION_RETENTION_DAYS` / `DLQ_RETENTION_DAYS`
(`0` disables a rule). A pass deletes at most 50,000 executions; the next
pass continues.

**Scaling workers.** `docker compose ... up -d --scale worker=N`. Each
process adds up to 17 database connections, so check the budget alert.
Scheduler replicas are standbys and add no throughput.

**Feature flags.** `GET /api/v1/admin/features`; toggle with
`PATCH /api/v1/admin/features/{flag}`. Flags are stored in Redis and audited.

| Flag (default on) | When off |
|---|---|
| `CANARY_ENABLED` | No synthetic canary jobs are injected |
| `CIRCUIT_BREAKER_ENABLED` | Failing hosts keep receiving calls |
| `BACKPRESSURE_ENABLED` | New work is scheduled even when queues are overloaded |
| `EVENT_SOURCING_ENABLED` | Execution timeline events are not recorded |
| `WEBHOOKS_ENABLED` | Deliveries are still recorded but not sent; once re-enabled, ones older than `WEBHOOK_MAX_AGE_HOURS` (6 h) are given up |

**Upgrading a dependency.** All versions are pinned exactly:
1. Bump the pin in `requirements.txt` (direct dependencies) or `frontend/package.json` (exact version).
2. If its indirect dependencies change, regenerate `constraints.txt`: in a clean **Linux, Python 3.13** environment, run `pip install -r requirements.txt`, then `pip freeze`, minus the packages listed in `requirements.txt`. Never list a direct dependency in `constraints.txt`.
3. Run the full suite: backend unit + integration, frontend tests, lint, Bandit, `npm audit`. Then rebuild the stack and run the smoke test.
4. Commit the pin and the lock together.

---

## 9. Client IP behind reverse proxies

The per-IP login limit and the audit log need the **real client address**.
Behind proxies, the API takes it from `X-Forwarded-For`, trusting only the
entries its own proxies added:
- Each proxy must **append** the address it received the request from (nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`, as in `frontend/nginx.conf`).
- Set `TRUSTED_PROXY_COUNT` to the number of proxies in front of the API. The client is then the entry the outermost proxy appended, `parts[-N]`. Anything further left was sent by the client and can be forged, so it is ignored.
- Requests whose header has fewer than `N` entries didn't come through your proxies and are keyed by the TCP peer.

| Deployment | `TRUSTED_PROXY_COUNT` |
|---|---|
| API reached directly (dev compose, port 8000 published) | `0` (default) |
| Bundled nginx in front (`docker-compose.prod.yml`, API port not published) | `1` (set in the compose file) |
| Cloud load balancer → bundled nginx → API | `2` |

**Never set it higher than the real number of proxies, or expose the API port
directly with it above 0.** Either way, clients could choose their own
rate-limit bucket by forging the header.

**Verified live:** behind nginx with the old default (`0`), every login
shared one bucket, nginx's own address. With `1`, the bucket was the client's
address, and a different forged `X-Forwarded-For` on every attempt still hit
`429` on attempt 6 of a limit of 5.

---

## 10. Configuration reference

All settings are environment variables. They are read at process start, so
restart a process after changing one. Times are in seconds unless noted.

**Required**

| Variable | Used by | Purpose |
|---|---|---|
| `DATABASE_URL` | all | `postgresql+asyncpg://user:pw@host:5432/db` (the sync engine is derived from it) |
| `REDIS_URL` | all | e.g. `redis://redis:6379/1` (default `redis://localhost:6379/1`) |
| `JWT_SECRET_KEY` | api | Signing key; rotating it logs everyone out |
| `POSTGRES_PASSWORD` | compose | Password for the bundled Postgres container (prod compose) |

**API**

| Variable | Default | Purpose |
|---|---|---|
| `CORS_ORIGINS` | `http://localhost:5173` | Allowed browser origins (comma-separated); not needed when the UI is served by the bundled nginx (same origin) |
| `ADMIN_EMAIL` | — | User with this email is promoted to ADMIN at API start-up |
| `API_RATE_LIMIT` / `API_RATE_WINDOW` | `100` / `60` | Requests per user per window |
| `AUTH_RATE_LIMIT` / `AUTH_RATE_WINDOW` | `20` / `120` | Login/register attempts per client IP per window |
| `TRUSTED_PROXY_COUNT` | `0` (prod compose: `1`) | Number of reverse proxies in front of the API; the client IP for rate limits and the audit log is the entry the outermost one appended to `X-Forwarded-For` (§9) |
| `WEB_CONCURRENCY` | `2` | gunicorn worker processes |
| `BIND` | `0.0.0.0:8000` | gunicorn bind address |
| `WORKER_TIMEOUT` / `GRACEFUL_TIMEOUT` | `60` / `30` | gunicorn: kill a stuck process / grace period on restart |
| `MAX_REQUESTS` / `MAX_REQUESTS_JITTER` | `10000` / `1000` | gunicorn: recycle a process after this many requests (guards against leaks) |
| `PROMETHEUS_MULTIPROC_DIR` | set in compose | Directory for multi-process metrics; must be set under gunicorn |
| `WORKER_METRICS_URL` / `WORKER_METRICS_TIMEOUT` | `http://localhost:9101` / `2` | Where the dashboard's worker-metrics proxy reads from (compose sets `http://worker:9101`) |

**Execution and retries**

| Variable | Default | Purpose |
|---|---|---|
| `MAX_WORKERS` | `10` | Threads per worker process |
| `MAX_RETRIES` / `BASE_RETRY_DELAY` | `3` / `2` | Retries before the DLQ; backoff `base × 2^(attempt−1)` |
| `JOB_EXECUTION_TIMEOUT` | `120` | Hard limit per run (HTTP jobs also have their own `timeout`, default 30 s) |
| `RATE_LIMIT_WINDOW` | `60` | Window for each job's `rate_limit_per_min` |
| `WORKER_POLL_TIMEOUT` | `5` | Longest idle backoff between empty queue polls |
| `VISIBILITY_TIMEOUT` | `30` | Grace period before a PENDING execution missing from every queue is re-queued |
| `RESULT_MAX_BYTES` | `16384` | Largest stored result; bigger results are kept as a truncated preview |
| `OUTBOUND_ALLOWED_HOSTS` | empty | SSRF guard exceptions: hostnames and/or CIDRs, comma-separated |

**Liveness and recovery**

| Variable | Default | Purpose |
|---|---|---|
| `HEARTBEAT_INTERVAL` | `10` | How often a worker heartbeats its running jobs |
| `HEARTBEAT_TIMEOUT` | `30` | Heartbeat age after which a job counts as orphaned; must be ≥ 2 × interval (checked at start-up) |
| `WATCHDOG_INTERVAL` | `15` | How often the leader looks for orphaned jobs |

**Circuit breaker and backpressure**

| Variable | Default | Purpose |
|---|---|---|
| `CIRCUIT_FAILURE_THRESHOLD` | `5` | Consecutive failures before a host's circuit opens |
| `CIRCUIT_COOLDOWN_SECONDS` | `30` | Time before a HALF_OPEN probe |
| `CIRCUIT_STATE_TTL` | `3600` | Redis expiry of circuit state |
| `CIRCUIT_MAX_OPEN_RETRIES` | `10` | Times a job waits on an open circuit before going to the DLQ |
| `BACKPRESSURE_WARN_THRESHOLD` / `_CRITICAL_THRESHOLD` | `1000` / `5000` | Ready-queue depth at which new work is held back (5 s / 30 s pauses) |

**Webhooks**

| Variable | Default | Purpose |
|---|---|---|
| `WEBHOOK_TIMEOUT` | `10` | Per-delivery HTTP timeout |
| `WEBHOOK_MAX_RETRIES` | `5` | Delivery attempts |
| `WEBHOOK_RATE_LIMIT_PER_MIN` | `30` | Deliveries per destination domain per minute |
| `WEBHOOK_MAX_AGE_HOURS` | `6` | Give up on a delivery after this long |

**Retention**

| Variable | Default | Purpose |
|---|---|---|
| `EXECUTION_RETENTION_DAYS` | `30` | Delete finished executions + events older than this; `0` disables |
| `DLQ_RETENTION_DAYS` | `90` | Delete DLQ entries older than this; `0` disables |
| `RETENTION_INTERVAL` | `3600` | Seconds between retention passes (minimum 60) |

**Monitoring, SLOs and canary**

| Variable | Default | Purpose |
|---|---|---|
| `METRICS_PORT` | worker `9101`, scheduler `9102` | Prometheus endpoint of that process |
| `SERVICE_NAME` | `api` | Labels DB-pool metrics and picks pool defaults (`api` / `worker` / `scheduler`); set by compose |
| `CANARY_INTERVAL_SECONDS` | `300` | How often the leader injects a canary job; `/health` reports `stale` after 3 intervals without a success |
| `CANARY_FAILURE_THRESHOLD` | `3` | Consecutive canary failures before the canary reports `failing` |
| `SLO_SUCCESS_RATE_TARGET` | `0.999` | Reported by `/admin/dlq/slo` |
| `SLO_LATENCY_P99_TARGET` | `5.0` | p99 execution duration target |
| `SLO_TIMELINESS_TARGET` / `SLO_TIMELINESS_THRESHOLD_SECONDS` | `0.999` / `30` | Share of runs that must start within the threshold of their schedule |

**Connections**

| Variable | Default | Purpose |
|---|---|---|
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | api `5`/`5` per process, worker `MAX_WORKERS+2`/`5`, scheduler `2`/`2` | Connection pool per process; budget: 41 of Postgres' 100 with the defaults |
| `DB_POOL_TIMEOUT` | `30` | Wait for a free connection before failing (counted in `db_pool_checkout_timeouts_total`) |
| `DB_POOL_RECYCLE` | `300` | Reconnect connections older than this (`-1` = never) |
| `REDIS_SOCKET_TIMEOUT` / `REDIS_CONNECT_TIMEOUT` | `5` / `5` | Redis client timeouts |
| `REDIS_HEALTH_CHECK_INTERVAL` | `30` | Idle-connection health check |

**Tests only:** `INTEGRATION_DATABASE_URL`, `INTEGRATION_REDIS_URL` (see [TESTING.md](TESTING.md)).
