# Job Scheduler

[![CI](https://github.com/vindeshwariprasad/Job-Schedular/actions/workflows/ci.yml/badge.svg)](https://github.com/vindeshwariprasad/Job-Schedular/actions/workflows/ci.yml)
![backend tests](https://img.shields.io/badge/backend%20tests-1375%20passed-brightgreen)
![frontend tests](https://img.shields.io/badge/frontend%20tests-359%20passed-brightgreen)
![coverage](https://img.shields.io/badge/coverage-90%25-brightgreen)
![python](https://img.shields.io/badge/python-3.13-blue)
![license](https://img.shields.io/badge/license-MIT-blue)

A distributed, self-hosted job scheduler: cron schedules, HTTP/compute jobs,
retries with backoff, a dead letter queue and a live dashboard, built with
**FastAPI, PostgreSQL, Redis and React**. It is designed around what goes wrong
in production: crashed workers, two schedulers at once, overload, slow
dependencies and malicious URLs. Every one of those cases is tested against
real Postgres and Redis and **measured** ([docs/RESULTS.md](docs/RESULTS.md)).

![Dashboard](docs/images/dashboard.png)

## In two minutes

**The problem.** Running background jobs on a schedule sounds easy until a
worker dies mid-job, a deploy starts a second scheduler, a retry storm blocks
every worker, or a job's URL points at your own database. Cron on one machine
handles none of that.

**The design.** Four independent processes share PostgreSQL (the source of
truth) and Redis (queues, locks, rate limits):

- the **API** (FastAPI, async);
- a **scheduler** (one leader plus standbys);
- **workers** (thread pools);
- a **React** dashboard.

**Three hard problems it solves:**

| Problem | Solution | Measured |
|---|---|---|
| A worker crashes mid-job: the job must not be lost, and a *healthy* long job must not run twice | Workers **heartbeat**; a **watchdog** recovers only jobs whose heartbeat stopped | Recovered in **40.6–43.2 s** with default settings; a 45 s job ran **exactly once** |
| A worker presumed dead finishes late and overwrites the newer run's result | Every run carries a **lease token** (fencing); results are written only by the current lease holder | **1/1** stale result discarded |
| Two schedulers both think they lead and double-schedule | **Atomic Lua scripts** check lock ownership on acquire, renew and release | **0** double-leader samples out of **170**, including a Redis outage and a leader crash |

## Architecture

```mermaid
flowchart LR
    U[Browser] -->|HTTPS| N["nginx + React UI"]
    N -->|/api, /ws| API["API<br/>FastAPI · gunicorn"]
    API <--> PG[("PostgreSQL<br/>source of truth")]
    API <--> R[("Redis<br/>queues · locks · rate limits · pub/sub")]
    subgraph Schedulers
      S1["Scheduler<br/>LEADER"]
      S2["Scheduler<br/>standby"]
    end
    S1 -->|due cron → executions| PG
    S1 -->|enqueue · promote retries| R
    S2 -.->|waits for leader lock| R
    subgraph Workers
      W1["Worker<br/>thread pool"]
      W2["Worker<br/>thread pool"]
    end
    R -->|claim| W1 & W2
    W1 & W2 -->|status · heartbeat · result| PG
    W1 & W2 -->|HTTP jobs| X[(External APIs)]
    S1 -->|webhooks| X
    R -->|execution updates| API -->|WebSocket| U
```

- **API:** stateless, so scale it out with more processes or containers.
- **Scheduler:** exactly one leader at a time (Lua-scripted Redis lock); standbys take over within the lock TTL.
- **Workers:** stateless, so add containers to scale.
- **Writes:** always go to the database first, then Redis. If the Redis push is lost, orphan recovery re-queues the job within about a minute.

### Execution lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING: scheduler creates (cron due)
    [*] --> BLOCKED: parent jobs not finished
    BLOCKED --> PENDING: all parents succeeded
    PENDING --> RUNNING: worker claims (row lock, rate limit ok)
    RUNNING --> SUCCESS: job finished (lease still valid)
    RUNNING --> PENDING: failed, retries left (waits in delay queue)
    RUNNING --> PENDING: RECOVERED - heartbeat stopped (watchdog)
    RUNNING --> FAILED: retries exhausted or blocked URL
    FAILED --> [*]: moved to dead letter queue
    SUCCESS --> [*]
    note right of FAILED: Replay from the DLQ creates a NEW execution
```

### Queues

```mermaid
flowchart LR
    SCH[Scheduler] -->|LPUSH| H[ready:high] & M[ready:medium] & L[ready:low]
    H & M & L -->|RPOPLPUSH, weighted 60/30/10| P[processing]
    P --> WK[Worker]
    WK -->|retry / rate-limited / circuit open| D[("delayed:* sorted sets<br/>score = due time")]
    D -->|atomic Lua promote, Redis clock| H & M & L
    WK -->|retries exhausted| F[failed + DLQ table]
```

### Failure handling: heartbeat, watchdog and lease fencing

```mermaid
sequenceDiagram
    participant W1 as Worker 1
    participant DB as PostgreSQL
    participant WD as Watchdog (scheduler leader)
    participant W2 as Worker 2
    W1->>DB: RUNNING, worker_id, lease L1, heartbeat_at = now()
    loop every 10 s
        W1->>DB: heartbeat_at = now() (database clock)
    end
    Note over W1: crashes or loses its network
    WD->>DB: heartbeat older than 30 s? (FOR UPDATE SKIP LOCKED)
    WD->>DB: RECOVERED → PENDING, attempt+1, lease cleared
    WD->>W2: re-queued
    W2->>DB: RUNNING, lease L2 → SUCCESS
    W1-->>DB: late SUCCESS with lease L1
    DB-->>W1: lease mismatch → result discarded
```

## Screenshots

| Execution timeline: a real watchdog recovery | Dead letter queue with replay |
|---|---|
| ![Timeline](docs/images/execution-timeline.png) | ![DLQ](docs/images/dlq.png) |

<details>
<summary>More screenshots</summary>

| | |
|---|---|
| ![Jobs](docs/images/jobs.png) | ![Cron preview](docs/images/job-detail-cron-preview.png) |
| **Jobs**: priorities, dependencies | **Schedule**: live preview of the next runs |
| ![Executions](docs/images/executions-result.png) | |
| **Executions**: stored results, per-row timeline | |

All screenshots come from a fresh stack with real job runs, captured by
[`scripts/screenshots.py`](scripts/screenshots.py) (re-run it when the UI changes).
</details>

## Features

**Scheduling and execution**
- **Cron schedules:** 5-field validation with errors that name the field; `@daily`-style shortcuts; a live preview of upcoming runs; pause, resume and max runs; 0–5 s jitter against thundering herds.
- **Job types:** HTTP call, string transform, safe math. Results are stored (capped at 16 KB) and shown in the UI.
- **Priority queues** (high/medium/low, weighted so low never starves) and **job dependencies** (a job waits until its parents succeed).
- **Idempotent job creation** with the `Idempotency-Key` header: Redis is the fast path, and a unique index in Postgres guarantees no duplicate even if Redis loses its data.
- **Webhooks** on completion: stored deliveries with retries and backoff, a per-domain rate limit and circuit breaker, and the same SSRF guard.

**Reliability**
- **Heartbeat + watchdog** for crashed workers; **lease fencing** against stale workers.
- **Retries with exponential backoff** (`base × 2^(attempt−1)`) in a Redis **delay queue**, so no worker thread sleeps.
- **Dead letter queue** with idempotent replay; **circuit breaker** per target host.
- **Leader election** with ownership-checked Lua scripts.
- **Backpressure:** under overload, new work waits but recovery keeps running.
- **Graceful shutdown:** in-flight jobs finish and keep heartbeating.
- **Degrades gracefully:** with Redis down, read-only API calls keep working (writes and login fail closed); with Postgres down, workers stop claiming and back off instead of spinning.
- **Retention:** finished executions and their events are deleted after 30 days and DLQ entries after 90, in small batches by the scheduler leader. Each job's latest run and anything still in the DLQ are kept.

**Security**
- JWT auth, bcrypt (off the event loop), 3 roles (ADMIN, USER, VIEWER), tenant isolation, an audit log.
- **Token revocation:** Sign Out revokes all of a user's tokens (all devices), and an admin can revoke a user's tokens. This works through a per-user token version that is checked on every request and WebSocket connection.
- Rate limits per IP (auth) and per user (API).
- **SSRF guard:** internal addresses are refused at creation *and* at send time; connections are pinned to the checked IP (stops DNS rebinding); redirects aren't followed.
- Equal-time login: an unknown username costs the same bcrypt check as a wrong password, so response time doesn't reveal which usernames exist.

**Operations**
- **44 Prometheus metrics** (multi-process under gunicorn), **4 alert rules**, a connection-pool budget, structured JSON logs with trace IDs.
- Live updates over **WebSocket**; feature flags; a synthetic canary; SLO reporting.
- Zero-downtime-friendly migrations (additive, indexes built `CONCURRENTLY`) and a one-shot `migrate` service.

## Quick start

**Docker (recommended):**
```bash
cp .env.docker.example .env.docker
python -c "import secrets; print(secrets.token_hex(32))"   # paste as JWT_SECRET_KEY in .env.docker
docker compose up --build
```

| URL | What |
|---|---|
| http://localhost:3000 | Dashboard |
| http://localhost:8000/docs | Interactive API docs (Swagger) |
| http://localhost:8000/health | Health check (Postgres, Redis, plus the job pipeline's canary) |
| http://localhost:8000/metrics | Prometheus metrics |

Check a running stack end to end: `make smoke` (see [scripts/smoke_test.py](scripts/smoke_test.py)).

**Local development** (Python 3.13, Node 20, a local Postgres and Redis):
```bash
python -m venv venv && source venv/bin/activate     # Windows: venv\Scripts\activate
pip install -r requirements.txt -c constraints.txt  # exact, pinned versions
cp .env.example app/.env                            # set DATABASE_URL, REDIS_URL, JWT_SECRET_KEY
make migrate                                        # PYTHONPATH=app alembic -c alembic.ini upgrade head
make dev                                            # API on :8000
cd app && python -m scheduler.main                  # terminal 2
cd app && python -m worker.main                     # terminal 3
make dev-frontend                                   # UI on :5173 (proxies /api to :8000)
make seed                                           # optional demo data
```

## API

All endpoints are under `/api/v1` and need `Authorization: Bearer <JWT>` (except register and login).
Lists use **cursor pagination**: `?cursor=…&direction=next|prev&size=…`, returning `{items, next_cursor, prev_cursor, has_more}`.
Errors are `{"detail": {"error_code": "...", "message": "..."}}`. The exceptions are responses produced before routing (429 rate limited, 503 rate limiter unavailable, and unhandled 500s), which are flat: `{"error_code": "...", "detail": "..."}`.
Full interactive reference: `/docs`.

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/register` · `POST /auth/login` · `GET /auth/me` · `POST /auth/logout` (revokes all of your tokens) |
| Jobs | `GET /jobs` · `POST /jobs` · `GET /jobs/{id}` · `DELETE /jobs/{id}` · `GET /jobs/{id}/dependents` · `GET /jobs/{id}/webhook-deliveries` |
| Schedules | `POST`, `GET`, `DELETE /jobs/{id}/schedule` · `PATCH /jobs/{id}/schedule/pause` · `PATCH /jobs/{id}/schedule/resume` · `POST /schedules/preview` |
| Executions | `GET /admin/dlq/executions` (incl. stored `result`) · `GET /admin/dlq/executions/{id}/events` (timeline) |
| Dead letter queue | `GET /admin/dlq` · `POST /admin/dlq/{execution_id}/replay` · `GET /admin/dlq/user-stats` · `GET /admin/dlq/execution-history` |
| Admin only | `GET /admin/dlq/global-stats` · `GET /admin/dlq/slo` · `GET /admin/dlq/queues` · `GET /admin/dlq/queues/details` · `PATCH /admin/users/{id}/role` · `POST /admin/users/{id}/revoke-tokens` · `GET /admin/features` · `PATCH /admin/features/{flag}` · `GET /admin/audit-log` |
| Monitoring | `GET /worker/metrics` · `GET /health` · `GET /metrics` · WebSocket `/ws/executions?token=…` |

That's **32** endpoints under `/api/v1`, plus health, metrics and the WebSocket.

## Configuration

The most important settings; the full reference is in [docs/OPERATIONS.md](docs/OPERATIONS.md).

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET_KEY` | — | Required connections and signing key |
| `MAX_WORKERS` | `10` | Threads per worker process |
| `MAX_RETRIES` / `BASE_RETRY_DELAY` | `3` / `2` s | Retry policy (the worker also honours per-job `retry_policies` rows, but no API sets them yet) |
| `JOB_EXECUTION_TIMEOUT` | `120` s | Hard limit per run (an HTTP job's own `timeout` defaults to 30 s) |
| `HEARTBEAT_INTERVAL` / `HEARTBEAT_TIMEOUT` / `WATCHDOG_INTERVAL` | `10` / `30` / `15` s | Crash detection (timeout must be ≥ 2 × interval) |
| `VISIBILITY_TIMEOUT` | `30` s | Grace period before a PENDING job missing from every queue is re-queued |
| `BACKPRESSURE_WARN_THRESHOLD` / `_CRITICAL_THRESHOLD` | `1000` / `5000` | Queue depth at which new work is held back |
| `OUTBOUND_ALLOWED_HOSTS` | empty | Exceptions to the SSRF guard (hostnames / CIDRs) |
| `RESULT_MAX_BYTES` | `16384` | Largest stored job result |
| `EXECUTION_RETENTION_DAYS` / `DLQ_RETENTION_DAYS` | `30` / `90` | Delete finished executions (+ events) / DLQ entries after this many days; `0` disables |
| `RETENTION_INTERVAL` | `3600` s | How often the scheduler leader runs retention |
| `AUTH_RATE_LIMIT` / `AUTH_RATE_WINDOW` | `20` / `120` s | Login/register attempts per IP |
| `API_RATE_LIMIT` / `API_RATE_WINDOW` | `100` / `60` s | API requests per user |
| `WEB_CONCURRENCY` | `2` | API processes under gunicorn (production) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | per service | Connection budget: API 20 + worker 17 + scheduler 4 = 41 of Postgres' 100 |
| `CORS_ORIGINS` | `http://localhost:5173` | Allowed browser origins |

Dependencies are pinned exactly (`requirements.txt` + `constraints.txt`), so CI, Docker and local development run identical versions.

## Testing and CI

| Level | What | Numbers |
|---|---|---|
| Unit + integration | `pytest`: integration tests run against **real** Postgres 16 and Redis 7 (locking, Lua scripts, migrations) | **1,375** tests, **91%** coverage |
| Frontend | Vitest + React Testing Library | **359** tests, **85%** coverage |
| Live scenarios | [`experiments/`](experiments/): real processes on fresh containers (worker crashes, Redis and Postgres outages, overload, SSRF, load) | **167/167** checks |
| End to end | [`scripts/smoke_test.py`](scripts/smoke_test.py) on a fresh Docker stack, including calls through nginx | **12/12** steps |

Key safety tests are **proven to catch their bug**: each was checked by putting the bug back and watching the test fail.
CI runs **10 jobs** on every push: lint, unit tests, integration tests, migration up/down/drift check, frontend lint and build, Docker build, the Docker Compose smoke test, and Python and npm security scans.

```bash
make test               # backend unit tests
make test-integration   # needs Postgres + Redis (see docs/TESTING.md)
make test-frontend      # or: cd frontend && npm run test:coverage
make lint && make security
python experiments/run_all.py   # all live scenarios (~15 min, needs Docker)
```

## Results

Highlights from [docs/RESULTS.md](docs/RESULTS.md) (laptop + Docker Desktop, every number reproducible):

- **Latency:** 50 users → **p95 43 ms**, 0 errors in 1,834 requests. A bug found by this test (bcrypt blocking the event loop) had pushed p95 to 970 ms; fixed.
- **Capacity:** **~200 req/s** with 0 errors on 2 API processes, the saturation point on this machine.
- **Deep pagination:** a page 50,000 rows deep reads **21 rows** (keyset) instead of **49,980** (OFFSET).
- **SSRF:** **24/24** internal URLs rejected at the API and **4/4** at send time; the internal service was reached **0** times.
- **Access control:** **36/36** unauthorized attempts refused, **0** server errors.
- **8 real bugs** found by this verification work, each fixed with a regression test ([list](docs/RESULTS.md#5-bugs-found-by-this-verification-work)).

## Project structure

```
app/                  FastAPI app, scheduler, worker (one codebase, three entry points)
├── api/              HTTP endpoints
├── scheduler/        leader loop, cron scheduling, watchdog, orphan recovery
├── worker/           worker loop, heartbeat, job executors, circuit breaker
├── queues/           Redis client, delay queue (Lua), rate limiter
├── services/         execution lifecycle, DLQ, dependencies, webhooks, idempotency, audit
├── utils/            cron validation, cursor pagination, SSRF guard, results
├── db/               models, migrations (Alembic), instrumented connection pools
├── metrics/          Prometheus metrics, SLOs
└── tests/            unit + integration tests
frontend/             React 19 + Vite + TanStack Query/Table + Tailwind (served by nginx)
experiments/          reproducible live scenarios behind docs/RESULTS.md
scripts/              smoke test, screenshot capture
loadtest/             Locust load test
monitoring/           Prometheus alert rules
docs/                 results, design decisions, failures, scaling, operations, testing
```

## Documentation

| Document | Read it for |
|---|---|
| [DESIGN.md](DESIGN.md) | Architecture overview, data model, request and job flow |
| [docs/RESULTS.md](docs/RESULTS.md) | Every measured number, with evidence and how to reproduce it |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Why each technology and design choice, and when I'd change it |
| [docs/FAILURES.md](docs/FAILURES.md) | What happens when each component fails (incl. FMEA table) |
| [docs/SCALING.md](docs/SCALING.md) | How it scales from 50K to 1M+ jobs/day, what breaks first, cost |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Deploying, migrations, alerts and what to do, full configuration |
| [docs/TESTING.md](docs/TESTING.md) | Test strategy, how to run each level |

## Known limitations

- **Single-node Redis and Postgres.** No Sentinel or replica yet; Redis is a single point of failure for queueing. Scaling paths are in [SCALING.md](docs/SCALING.md).
- **At-least-once delivery.** A job can run more than once, for example when a worker dies right after calling an external API. HTTP job targets should be idempotent. Exactly-once is not possible across an external call.
- **Pickup latency up to 5 s after idle periods.** Workers poll with backoff rather than blocking on one queue, which would starve the other priorities (a deliberate trade-off).
- **One-minute cron resolution.** Standard 5-field cron; no seconds.
- **Measured on a laptop.** The numbers above describe one machine, not production traffic.

## License

MIT, see [LICENSE](LICENSE).
