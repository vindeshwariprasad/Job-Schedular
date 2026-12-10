# System Design: Job Scheduler

An overview of how the system is built and why it behaves correctly when parts
of it fail. It deliberately stays at overview level and links out for depth:

| For | See |
|---|---|
| Every measured number (latency, recovery times, security tests) | [docs/RESULTS.md](docs/RESULTS.md) |
| Why each technology / design choice, alternatives, when I'd change it | [docs/DECISIONS.md](docs/DECISIONS.md) |
| What happens when each component fails, plus the FMEA table | [docs/FAILURES.md](docs/FAILURES.md) |
| Scaling tiers, what breaks first, cost | [docs/SCALING.md](docs/SCALING.md) |
| Deploying, migrations, alerts, full configuration | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| Test strategy | [docs/TESTING.md](docs/TESTING.md) |

---

## 1. Problem and goals

Teams need background work to run on a schedule: calling APIs, transforming
data, computing reports. That work must keep running when individual machines
fail. Cron on one VM offers no retries, no visibility and no failover; managed
schedulers mean vendor lock-in.

**Goals**
- Run every scheduled job **at least once**, even if a worker or scheduler crashes.
- Never run a healthy job twice because it is slow, and never let a stale worker overwrite a newer result.
- Stay responsive under overload: hold back new work, but keep recovery running.
- Be safe with user-supplied input: URLs (SSRF), expressions, cursors.
- Be observable: metrics, alerts, structured logs, a per-execution event timeline.

**Non-goals**
- Exactly-once side effects on external systems (impossible across an external call; see [DECISIONS.md](docs/DECISIONS.md)).
- Sub-minute schedules (standard 5-field cron).
- Multi-region operation.

---

## 2. Components

```mermaid
flowchart TB
    subgraph Client
      UI["React SPA<br/>(nginx in Docker)"]
    end
    subgraph Stateless
      API["API: FastAPI + async SQLAlchemy<br/>gunicorn × N uvicorn workers"]
      SCH["Scheduler × N<br/>1 leader, rest standby"]
      WRK["Worker × N<br/>thread pool (MAX_WORKERS)"]
    end
    subgraph State
      PG[("PostgreSQL 16<br/>source of truth")]
      RD[("Redis 7<br/>queues · leader lock · rate limits<br/>delay queue · circuit state · pub/sub")]
    end
    UI -->|REST /api/v1, WebSocket /ws| API
    API --> PG
    API --> RD
    SCH --> PG
    SCH --> RD
    WRK --> PG
    WRK --> RD
    WRK -->|HTTP jobs, via SSRF guard| EXT[(External APIs)]
    SCH -->|webhooks, via SSRF guard| EXT
```

| Process | Responsibilities | Talks to |
|---|---|---|
| **API** | Auth (JWT), job and schedule CRUD, validation (cron, SSRF, expressions), idempotency keys, cursor-paginated lists, DLQ replay, admin endpoints, WebSocket push of execution updates, `/health`, `/metrics` | Postgres (async), Redis |
| **Scheduler** | Leader election; due cron schedules become executions; promotes delayed retries; **watchdog** (recovers crashed workers' jobs); orphan recovery; unblocks dependent jobs; webhook delivery; backpressure; canary; retention | Postgres (sync), Redis, webhook receivers |
| **Worker** | Claims executions by priority; rate limiting; circuit breaker; runs the job with a hard timeout; **heartbeats** while running; records results under a **lease**; retries / DLQ; live updates | Postgres (sync), Redis, external APIs |
| **Frontend** | Dashboard, jobs, schedules (with live cron preview), executions (results + timeline), DLQ (replay), queues, metrics | API only (same origin via nginx) |

All three backend processes run from **one codebase and one Docker image**
with different entry points. A one-shot `migrate` service applies database
migrations before any of them start.

**Why separate processes?** Fault isolation (a worker crash can't take down
the API), independent scaling (add workers by queue depth), and different
resource profiles (the API is I/O-bound and async; workers run blocking job
code in threads). The trade-off, more containers to run, is handled by Compose.
Details: [DECISIONS.md](docs/DECISIONS.md).

---

## 3. Data model

```mermaid
erDiagram
    users ||--o{ jobs : owns
    jobs ||--o| schedules : "has 0..1"
    jobs ||--o{ executions : runs
    jobs ||--o{ job_dependencies : "depends on (max 3)"
    jobs ||--o| retry_policies : "optional override"
    jobs ||--o{ webhook_deliveries : notifies
    executions ||--o{ execution_events : "timeline"
    executions ||--o| dead_letter_jobs : "if retries exhausted"
    users ||--o{ audit_logs : performs

    users {
        int id PK
        string username UK
        string email UK
        string hashed_password
        string role "ADMIN, USER or VIEWER"
        int token_version "bumped to revoke all tokens"
    }
    jobs {
        int id PK
        int user_id FK
        string name
        string task_type "api_call, string_manipulation, math"
        json payload
        string priority "HIGH, MEDIUM, LOW"
        int rate_limit_per_min
        string webhook_url
        bool is_active
        string idempotency_key "unique per user when set"
        string idempotency_hash
    }
    schedules {
        int id PK
        int job_id FK
        string cron_expression
        timestamptz next_run_at
        string status "active, paused, completed"
        int max_runs
        int run_count
    }
    executions {
        int id PK
        int job_id FK
        string execution_id UK
        string trace_id
        string status
        int attempt
        string worker_id
        timestamptz heartbeat_at
        string lease_token
        json result
        string error
        float schedule_delay_seconds
    }
    execution_events {
        int id PK
        string execution_id
        string event_type
        text metadata_json
        timestamptz created_at
    }
    dead_letter_jobs {
        int id PK
        int job_id
        string execution_id
        json payload
        string error
        timestamptz failed_at
    }
    job_dependencies {
        int id PK
        int job_id FK
        int depends_on_job_id FK
    }
    retry_policies {
        int job_id PK
        int max_retries
        int base_delay_seconds
    }
    webhook_deliveries {
        int id PK
        int job_id FK
        string execution_id
        string status
        int attempt
        timestamptz next_attempt_at
        int http_status_code
    }
    audit_logs {
        int id PK
        int user_id
        string action
        string resource_type
        string resource_id
        string ip_address
    }
```

**Indexes that matter**

| Index | Serves |
|---|---|
| `schedules.next_run_at` | The scheduler's "what is due?" scan |
| `jobs (user_id, id)`, `executions (job_id, id)`, `dead_letter_jobs (job_id, id)`, `webhook_deliveries (job_id, id)`, `audit_logs (created_at, id)` | Keyset (cursor) pagination: a deep page reads only one page of rows |
| Partial `executions (heartbeat_at) WHERE status='RUNNING'` | The watchdog's stale-heartbeat scan; it only holds running rows |
| Partial `executions (status) WHERE status='BLOCKED'` | The sweep that unblocks dependent jobs |
| `webhook_deliveries (status, next_attempt_at)` | Picking deliveries that are due |
| Unique `executions.execution_id`, `job_dependencies (job_id, depends_on_job_id)` + check `job_id != depends_on_job_id` | Integrity |

**Migrations:** 14 Alembic revisions, single head. Changes are additive and
nullable, so they're safe during a rolling deploy, and indexes are created
`CONCURRENTLY` so writes aren't blocked. CI runs upgrade, drift check,
one-step rollback and a full round trip on every push.

**Deleting a job** removes its schedule, executions, DLQ rows, retry policy
and dependency links in application code (explicit order, audited). With
`?cascade=true` it also deletes every job that depends on it, transitively;
without it, dependent jobs are kept and only lose that dependency.

---

## 4. How a job flows through the system

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API
    participant PG as PostgreSQL
    participant S as Scheduler (leader)
    participant R as Redis
    participant W as Worker
    U->>API: POST /jobs (+ Idempotency-Key), POST /jobs/{id}/schedule
    API->>API: validate cron, URL (SSRF), expression
    API->>PG: job + schedule (next_run_at)
    loop every 0.5–10 s (adaptive)
        S->>R: still leader? (Lua renew)
        S->>R: queue depth → backpressure?
        S->>PG: due schedules FOR UPDATE SKIP LOCKED
        S->>PG: execution PENDING (or BLOCKED), next_run_at + jitter, COMMIT
        S->>R: LPUSH ready:{priority}
        S->>R: promote due delayed retries (Lua)
    end
    W->>R: RPOPLPUSH ready:* → processing (weighted 60/30/10)
    W->>PG: lock row, then PENDING → RUNNING (worker_id, lease, heartbeat)
    W->>W: rate limit · circuit breaker · run with timeout (heartbeat every 10 s)
    alt success and lease still ours
        W->>PG: SUCCESS + result (one commit), events
        W->>PG: unblock dependent jobs + webhook delivery row
    else failure, retries left
        W->>R: ZADD delayed:{priority} (due = now + base × 2^(attempt−1))
    else retries exhausted / blocked URL
        W->>PG: FAILED + DLQ row + events (one commit)
    end
    W->>R: PUBLISH execution:updates
    R-->>API: pub/sub → WebSocket → dashboard
```

Key points:

1. **The database first, then Redis.** The scheduler commits the execution before pushing it to Redis. If the push is lost (crash, Redis restart), **orphan recovery** (every 30 s on the leader) re-queues PENDING executions older than `VISIBILITY_TIMEOUT` that are in no Redis list (ready, processing or delayed). Nothing is lost; at worst it is delayed by about a minute. This is ordered writes plus reconciliation, *not* two-phase commit.
2. **Claiming is non-blocking.** Workers poll the three priority lists in weighted order (60% high-first, 30% medium-first, 10% low-first, so low never starves), backing off up to 5 s when idle. A blocking pop would wait on one list and starve the others.
3. **Exactly one claimant per execution.** The worker locks the row and only proceeds if it is still PENDING, so duplicate queue entries are harmless.
4. **Outcomes are fenced.** Before writing SUCCESS or a failure, the worker re-reads the row under a lock and checks it still holds the lease. If the watchdog has since recovered the job, the late result is discarded.
5. **Retries never sleep in a worker.** They wait in a Redis sorted set scored by due time; the scheduler promotes them atomically with a Lua script that uses the Redis clock.

---

## 5. Execution lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING: scheduler (cron due) or DLQ replay (new execution)
    [*] --> BLOCKED: parents not yet succeeded
    BLOCKED --> PENDING: all parents succeeded
    PENDING --> RUNNING: claimed (row lock, rate limit passed)
    PENDING --> PENDING: rate-limited or circuit open, waits in delay queue
    RUNNING --> SUCCESS: finished, lease valid, result stored
    RUNNING --> PENDING: failed with retries left (RETRYING)
    RUNNING --> PENDING: heartbeat lost (RECOVERED by watchdog)
    RUNNING --> FAILED: retries exhausted, blocked URL, or circuit open too long
    FAILED --> [*]: DLQ row and webhook
    SUCCESS --> [*]: dependents unblocked and webhook
```

Every transition is also written to `execution_events` (CREATED, STARTED,
SUCCEEDED, FAILED, RETRYING, RATE_LIMITED, BLOCKED, DLQ, REPLAYED, RECOVERED,
WEBHOOK_SENT, WEBHOOK_FAILED), which the UI shows as a per-execution timeline.
A test fails if any event type has no UI label.

---

## 6. Reliability mechanisms

| Mechanism | What it guarantees | How (where) |
|---|---|---|
| **Leader election** | At most one scheduler acts; a crashed leader is replaced | Redis key with a 30 s TTL. Acquire, renew and release are **Lua scripts that check ownership**, so an instance can't overwrite or delete another's lock. After a Redis blip, the old leader resumes at once. Standbys retry every 5 s. (`scheduler/runner.py`) |
| **Heartbeat** | Proof that a RUNNING job's worker is alive | One batched UPDATE per worker every `HEARTBEAT_INTERVAL` (10 s), using the **database clock** (immune to host clock skew). (`worker/heartbeat.py`) |
| **Watchdog** | Crashed workers' jobs are recovered; healthy long jobs are not | Every `WATCHDOG_INTERVAL` (15 s) on the leader: RUNNING rows with a heartbeat older than `HEARTBEAT_TIMEOUT` (30 s), `FOR UPDATE SKIP LOCKED`, batches of 100 (max 1000 per run). A crash counts as an attempt; past max retries → DLQ. (`scheduler/watchdog.py`) |
| **Lease fencing** | A presumed-dead worker can't record a stale result | A fresh `lease_token` per run, checked under a row lock before any outcome is written. (`worker/worker.py`) |
| **Delay queue** | Waits (retry backoff, rate limit, circuit cooldown) never occupy a thread | Sorted sets `queue:delayed:{high,medium,low}`; atomic Lua promotion; recovery counts delayed jobs as queued. (`queues/delay_queue.py`) |
| **Retries + DLQ** | Transient failures retry; permanent ones are kept for inspection and replay | `base × 2^(attempt−1)` backoff; status, events and the DLQ row saved in **one commit**; replay creates a new execution and is idempotent (no second replay while one is in flight). (`services/execution_lifecycle.py`, `services/dlq_service.py`) |
| **Backpressure** | Overload doesn't snowball, and recovery keeps working | Above WARN/CRITICAL queue depth, only *new* executions are held; delayed promotion, watchdog, recovery, the unblock sweep and webhooks keep running. |
| **Rate limiting** | A job can't hammer its target; users can't flood the API | Per-job sliding window (Redis sorted sets); per-user API limit and per-IP auth limit in middleware. |
| **Circuit breaker** | A failing target stops receiving calls for a cooldown | Per target host: CLOSED → OPEN after 5 failures → HALF_OPEN probe after 30 s; jobs blocked by an open circuit wait in the delay queue (up to 10 times, then DLQ). (`worker/circuit_breaker.py`) |
| **Webhooks** | Completion notifications survive outages | A delivery row is stored right after the outcome is committed; retries with backoff (up to 5 attempts, 6 h max age), per-domain rate limit and circuit breaker, delivered by the scheduler leader through the SSRF guard. (`services/webhook_service.py`) |
| **Dependencies** | A job runs only after its parents succeed | Up to 3 parents per job; cycles rejected; executions wait as BLOCKED and are released when parents succeed (row-locked, so two parents finishing at once can't double-release). (`services/dependency_service.py`) |
| **Graceful shutdown** | Deploys don't drop work | Workers finish in-flight jobs (still heartbeating), then stop; the scheduler releases its lock. |
| **Database backoff** | A Postgres outage doesn't turn into a claim/fail/re-queue spin | Connection errors pause claiming with exponential backoff (1 s → 30 s); the first success resets it. (`worker/worker.py`) |
| **Retention** | History tables stay bounded | Hourly on the leader: finished executions + events after 30 days, DLQ entries after 90, in batches of 1,000 with one short transaction each. A job's latest finished run (dependencies read it) and DLQ-referenced runs are kept. (`scheduler/retention.py`) |

What each of these does under every failure, and how quickly, is in
[FAILURES.md](docs/FAILURES.md); the measured numbers are in [RESULTS.md](docs/RESULTS.md).

---

## 7. API design

- **Versioned** under `/api/v1`; 32 endpoints; interactive docs at `/docs`.
- **Errors:** `{"detail": {"error_code": "...", "message": "..."}}` with stable, machine-readable codes (for example `INVALID_CRON`, which also names the bad field, `INVALID_CURSOR` and `WORKER_METRICS_UNAVAILABLE`). Responses produced in middleware before routing (429, the rate limiter's 503, unhandled 500) are flat: `{"error_code": "...", "detail": "..."}`.
- **Pagination:** keyset cursors on every list (`cursor`, `direction`, `size` → `items`, `next_cursor`, `prev_cursor`, `has_more`). Cursors are opaque, validated and scoped to the list they came from; a tampered or foreign cursor returns `400`, never another user's data. No total counts (a `COUNT(*)` on every page is what keyset avoids); totals come from the stats endpoints.
- **Idempotency:** `POST /jobs` accepts `Idempotency-Key`. **Redis is the fast path:** the key is claimed with `SET NX` (60 s placeholder) and then stores the response for 24 h. **Postgres is the guarantee:** the job row stores the key and a hash of the request body under a unique `(user_id, idempotency_key)` index, so a retry still returns the original job if Redis lost the key. Two concurrent requests can't both insert: the loser hits the index and returns the winner's job. The same key with a different body gives `422`.
- **Tenant isolation:** every query is scoped to the current user's jobs (admins can see all where intended).
- **Cron preview:** `POST /schedules/preview` returns the next runs or a field-level error. The UI uses it as you type.

---

## 8. Security

| Layer | Measure |
|---|---|
| Authentication | JWT (HS256, 24 h), **revocable**: each user has a `token_version`, tokens carry the version they were issued with, and a mismatch is rejected on every request and WebSocket connect. Sign Out (`POST /auth/logout`) revokes all of a user's tokens; admins can revoke any user's (`POST /admin/users/{id}/revoke-tokens`, audited). The user row is loaded on every request anyway, so the check costs no extra query. bcrypt (cost 12) runs **in a worker thread**, so it never blocks the event loop. An unknown username costs the same bcrypt check as a wrong password, so timing doesn't reveal which usernames exist. |
| Authorization | Roles ADMIN > USER > VIEWER: VIEWER is read-only, admin endpoints require ADMIN, and users can't change their own role. Ownership is checked on every job, schedule, execution, DLQ entry and webhook. |
| Abuse limits | Per-IP auth rate limit, per-user API rate limit (Redis-backed, shared across API processes). Behind a reverse proxy, the client IP is the `X-Forwarded-For` entry appended by the outermost trusted proxy (`TRUSTED_PROXY_COUNT`), so a client can't forge its way into a fresh bucket; the audit log records the same address. If Redis is down, reads are served without limits (counted in `api_rate_limit_fail_open_total`); writes and login/register fail closed with 503. |
| **SSRF** | User URLs (job targets, webhooks) are checked **at creation** (scheme, credentials, internal names, IP literals incl. odd notations) **and at send time** (DNS resolution: every resolved address must be public). The connection then goes to the **vetted IP** with the original Host/SNI, so DNS rebinding can't swap in an internal address. Redirects aren't followed. A blocked URL fails at once to the DLQ. Exceptions only via `OUTBOUND_ALLOWED_HOSTS`. (`utils/outbound.py`) |
| Input validation | Pydantic schemas; strict 5-field cron; math evaluated by a sandboxed, size-bounded evaluator (no `eval`); string jobs restricted to letters; bounded results (16 KB). |
| Data exposure | Explicit response models: internal fields (`worker_id`, `lease_token`) never leave the API. Error messages never reveal internal IPs. Worker metrics require login. |
| Audit | Admin and state-changing actions recorded: job/schedule create, delete, pause, resume; DLQ replay; role and feature-flag changes; token revocation by an admin. |

Every class of attack above is exercised by tests and the live experiments
(e.g. 36/36 unauthorized attempts refused; 24/24 internal URLs rejected).

---

## 9. Observability

- **Metrics:** 44 Prometheus metrics across executions, queues (incl. per priority and delayed), worker heartbeats, the watchdog, stale results, blocked outbound requests, backpressure, leader status, DB pools (in use, capacity, checkout wait, timeouts) and SLIs. The API runs several gunicorn processes, so metrics use **multi-process mode** and every scrape is correct for the whole API.
- **Alerts:** 4 Prometheus rules (`monitoring/alerts.yml`): pool saturation, pool checkout timeouts, slow checkouts, connection budget near Postgres' limit.
- **Logs:** structured JSON with `request_id`, `trace_id`, `execution_id`, `job_id`, so one execution can be followed across API → scheduler → worker.
- **Timeline:** every execution's events, visible in the UI.
- **Canary:** every 5 minutes the leader injects a synthetic job that the worker processes without touching the database; the scheduler and worker record injection and success times in Redis, so `/health` reports the pipeline as `healthy`, `pending`, `stale` (nothing completed for 3 intervals: workers down or no leader) or `failing`. The canary is informational: it doesn't change `/health`'s status code, so a load balancer never pulls healthy API instances because workers are down ([OPERATIONS.md](docs/OPERATIONS.md) §6).
- **SLOs:** success rate 99.9%, p99 latency 5 s, 99.9% of runs starting within 30 s of their schedule (targets, reported by `/admin/dlq/slo`).

---

## 10. Deployment

```mermaid
flowchart LR
    subgraph compose["docker compose"]
      FE["frontend<br/>nginx :80 → host :3000"]
      MIG["migrate<br/>(one-shot)"]
      API["api<br/>gunicorn × WEB_CONCURRENCY"]
      SCH[scheduler]
      WRK[worker]
      PG[(postgres)]
      RD[(redis)]
    end
    MIG -->|completes first| API & SCH & WRK
    FE -->|/api /ws /health| API
    API --> PG & RD
    SCH --> PG & RD
    WRK --> PG & RD
    API -->|/worker/metrics| WRK
```

- `migrate` must finish successfully before the API, scheduler or worker starts, so no process ever runs against an old schema.
- nginx serves the SPA and proxies `/api`, `/ws` and `/health` to the API (same origin, no CORS needed in production), forwarding the original `Host` including the port, and appending the client address to `X-Forwarded-For` (the API trusts exactly that one proxy: `TRUSTED_PROXY_COUNT=1`).
- **Connection budget:** each process sizes its pool from env. Defaults: API 2 × (5 + 5) = 20, worker (10 + 2) + 5 = 17, scheduler 2 + 2 = 4, so **41 of Postgres' 100** connections. An alert fires if the total approaches the limit.
- Dependencies are pinned exactly (`requirements.txt` + `constraints.txt`), so CI, Docker and local development run identical versions.

Runbook, upgrade procedure and every setting: [OPERATIONS.md](docs/OPERATIONS.md).

---

## 11. Known limitations and next steps

| Limitation | Impact | Next step |
|---|---|---|
| Single Redis and single Postgres | Redis is a single point of failure for queueing (Postgres stays the source of truth: orphan recovery refills queues after a Redis restart) | Redis Sentinel; Postgres replica + PgBouncer ([SCALING.md](docs/SCALING.md)) |
| At-least-once delivery | A job can run twice, e.g. if a worker dies right after calling an external API | Pass an idempotency key to targets; exactly-once is impossible across an external call |
| Pickup latency up to 5 s after idle | First job after a quiet period waits for the next poll | Accepted trade-off (see §4) |
| Per-job retry policies can't be set | The worker honours `retry_policies` rows, but no API or UI creates them | Add them to the job API and UI |
| Listing a user's executions joins through `jobs` | Fine at current scale; at very large scale it should be a direct index | Denormalise `user_id` onto `executions` (see [SCALING.md](docs/SCALING.md)) |
| One-minute cron resolution | No sub-minute schedules | A different trigger model if ever needed |
| Tokens are long-lived (24 h) and kept in `localStorage` | Revocation works, but only once someone notices the theft; an XSS bug could read the token | Short-lived access tokens + refresh tokens in an httpOnly cookie |
| Signing out signs out every device | Revocation is per user, not per session | A session table (per-device tokens) if per-device sign-out is needed |
