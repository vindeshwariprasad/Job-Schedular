# Design Decisions

Why the system is built the way it is. Each decision follows the same shape:
**Context → Options → Decision → Why → When I'd change it.** Numbers quoted
here come from [RESULTS.md](RESULTS.md); how the pieces fit together is in
[DESIGN.md](../DESIGN.md).

| # | Decision | Area |
|---|---|---|
| 1 | [Custom Redis queues instead of Celery / RabbitMQ / Kafka](#1-custom-redis-queues-instead-of-celery-rabbitmq-or-kafka) | Queueing |
| 2 | [Non-blocking `RPOPLPUSH` polling instead of blocking pops](#2-non-blocking-rpoplpush-polling-instead-of-blocking-pops) | Queueing |
| 3 | [A Redis sorted-set delay queue for every wait](#3-a-redis-sorted-set-delay-queue-for-every-wait) | Queueing |
| 4 | [Database first, then Redis; reconciliation instead of an outbox](#4-database-first-then-redis-reconciliation-instead-of-an-outbox) | Consistency |
| 5 | [At-least-once delivery with lease fencing](#5-at-least-once-delivery-with-lease-fencing) | Consistency |
| 6 | [Heartbeat + watchdog instead of a visibility timeout](#6-heartbeat--watchdog-instead-of-a-visibility-timeout) | Failure detection |
| 7 | [Leader election with ownership-checked Lua scripts](#7-leader-election-with-ownership-checked-lua-scripts) | Coordination |
| 8 | [`FOR UPDATE SKIP LOCKED` for claiming schedules](#8-for-update-skip-locked-for-claiming-schedules) | Coordination |
| 9 | [Backpressure holds back new work only](#9-backpressure-holds-back-new-work-only) | Overload |
| 10 | [PostgreSQL instead of MongoDB](#10-postgresql-instead-of-mongodb) | Storage |
| 11 | [Keyset (cursor) pagination instead of OFFSET + COUNT](#11-keyset-cursor-pagination-instead-of-offset--count) | API |
| 12 | [FastAPI + Pydantic](#12-fastapi--pydantic) | API |
| 13 | [Async API, synchronous workers](#13-async-api-synchronous-workers) | Concurrency |
| 14 | [JWT access tokens instead of server sessions](#14-jwt-access-tokens-instead-of-server-sessions) | Security |
| 15 | [SSRF guard checked at send time, with DNS pinning](#15-ssrf-guard-checked-at-send-time-with-dns-pinning) | Security |
| 16 | [gunicorn + multi-process Prometheus metrics](#16-gunicorn--multi-process-prometheus-metrics) | Operations |
| 17 | [Prometheus for metrics](#17-prometheus-for-metrics) | Operations |
| 18 | [React + TanStack Query, no global store](#18-react--tanstack-query-no-global-store) | Frontend |
| 19 | [Exact dependency pinning](#19-exact-dependency-pinning) | Operations |
| 20 | [Measure it for real, not only unit-test it](#20-measure-it-for-real-not-only-unit-test-it) | Engineering |

---

## 1. Custom Redis queues instead of Celery, RabbitMQ or Kafka

**Context.** The system needs priority queues, retries with backoff, a dead
letter queue, crash recovery and per-job rate limits. Redis was already
required for rate limiting, the leader lock and pub/sub.

| Option | For | Against |
|---|---|---|
| **Redis lists + sorted sets (chosen)** | No extra broker; every queue is inspectable (`LRANGE`); full control over priorities, retries, recovery and fencing | We own the correctness (recovery, fencing, promotion); Redis is a single point of failure until replicated |
| Celery + RabbitMQ/Redis | Mature, retries built in | Another abstraction layer; heartbeat/fencing semantics are Celery's, not ours; per-job policies and a queryable DLQ need custom work anyway |
| RabbitMQ directly | Acks, redelivery, priorities | Another stateful service to run; redelivery after consumer death is still at-least-once, so fencing is still needed |
| Kafka | Durable log, huge throughput, replay | Overkill for thousands–millions of jobs/day; partition-ordered consumption fits streams better than scheduled jobs |

**Decision.** Redis lists (one per priority) plus sorted sets for delayed
work, with PostgreSQL as the source of truth.

**Why.** At this scale the queue logic is small, and owning it is what made
the reliability features possible: heartbeat-based recovery, lease fencing,
atomic promotion and accurate orphan detection. Because Postgres holds the
truth, losing Redis loses no jobs: orphan recovery refills the queues.

**When I'd change it.** At sustained very high throughput, or when other
teams need the queue as a shared product, I'd move to a managed broker (SQS,
or Kafka for event streams) and keep the fencing and recovery semantics on top.

## 2. Non-blocking `RPOPLPUSH` polling instead of blocking pops

**Context.** Workers must claim jobs from three priority lists, and a claim
must survive a crash (the item moves atomically into a `processing` list).

| Option | For | Against |
|---|---|---|
| `BRPOPLPUSH` / `BLMOVE` on one list | Instant pickup | Blocks on *one* list: the other priorities starve; with a socket timeout shorter than the block it raised and **crashed the worker** (seen in development) |
| `BLPOP` on several lists | Instant, multi-list | Not atomic with a processing list: a crash between pop and processing loses the job |
| **`RPOPLPUSH` per list, weighted order, idle backoff (chosen)** | Atomic claim; weighted priorities (60/30/10, low never starves); no blocking calls to time out | Up to 5 s pickup latency after an idle period |

**Decision.** Try the lists in weighted order with non-blocking `RPOPLPUSH`;
when all are empty, back off from 0.1 s up to `WORKER_POLL_TIMEOUT` (5 s).

**Why.** Correctness and fairness beat the last few seconds of idle latency:
schedules have minute resolution, and under load pickup is immediate because
the backoff resets after each job.

**When I'd change it.** If sub-second latency after idle mattered, I'd add a
Redis pub/sub "wake up" nudge on enqueue, or one blocking `BLMOVE` per
priority in separate threads.

## 3. A Redis sorted-set delay queue for every wait

**Context.** Retry backoff, rate-limit waits and circuit-breaker cooldowns all
mean "run this later". The original code slept *inside the worker thread*.

| Option | For | Against |
|---|---|---|
| `time.sleep` in the worker | Trivial | Blocks a thread per waiting job; meanwhile the job is PENDING and in no queue, so recovery **ran it again** |
| Re-queue immediately | Simple | Hot loops against an open circuit or rate limit |
| **Sorted set scored by due time, promoted by the scheduler (chosen)** | No thread blocked; recovery sees delayed jobs as queued; one mechanism for all waits | Promotion depends on the scheduler leader running |

**Decision.** `queue:delayed:{high,medium,low}` sorted sets. The leader
promotes due items with an atomic Lua script that uses the **Redis clock**,
so host clock skew doesn't matter and an item can't be promoted twice.

**Why.** Measured: with **one** worker thread, another job ran **0.4 s** into
a 40 s backoff, and the retry was promoted at **40.0 s** and ran exactly once
([RESULTS §1.4](RESULTS.md#14-retry-waits-never-block-a-worker)).

**When I'd change it.** With a managed broker that supports delayed delivery
natively (e.g. SQS delay, RabbitMQ delayed exchange), I'd use that.

## 4. Database first, then Redis; reconciliation instead of an outbox

**Context.** Creating an execution writes to Postgres *and* pushes to Redis.
The two can't commit atomically.

| Option | For | Against |
|---|---|---|
| Redis first, then DB | — | A worker can pick up an execution whose row doesn't exist (yet, or ever) |
| Two-phase commit | Atomic in theory | Redis can't take part; a coordinator adds latency and failure modes |
| Transactional outbox + relay | No reconciliation scan; clean event stream | One more table and process; the relay itself needs recovery |
| **DB commit first, then push; periodic orphan recovery (chosen)** | Simple; the DB is the source of truth; recovery also covers Redis restarts | A lost push delays a job by up to about a minute |

**Decision.** Commit first; if the push is lost, orphan recovery (every 30 s
on the leader) re-queues PENDING executions that are in no Redis list
(ready, processing or delayed).

**Why.** One mechanism covers both "crashed between the two writes" and
"Redis lost its data". A duplicate queue entry is harmless because workers
lock the row and only run PENDING executions.

**When I'd change it.** If other services needed a reliable event stream of
job changes, I'd move to an outbox with a relay (or CDC from Postgres).

## 5. At-least-once delivery with lease fencing

**Context.** A job's side effects (an HTTP call) happen outside our database.

| Option | For | Against |
|---|---|---|
| At-most-once | Never duplicates | Silently loses jobs when a worker dies, unacceptable for a scheduler |
| Exactly-once | Ideal | **Impossible across an external call**: if a worker dies after the target processed the request but before we recorded it, nobody can know whether to retry |
| **At-least-once + fencing (chosen)** | Never loses a job; duplicates only in genuine crash windows; stale workers can't corrupt state | Targets should be idempotent |

**Decision.** At-least-once. Every run gets a fresh `lease_token`; before
recording any outcome, the worker re-reads the row under a lock and writes
only if the token is still its own.

**Why.** Without fencing, a worker that was paused (GC, network partition)
but not dead could finish *after* the watchdog handed the job to someone else
and overwrite the newer result. Measured: the late result was **discarded
1/1** times and only the current run's result was recorded
([RESULTS §1.3](RESULTS.md#13-a-stale-worker-cant-overwrite-a-newer-result-lease-fencing)).

**When I'd change it.** For payment-like jobs I'd pass an idempotency key
(the execution ID) to the target so duplicates are harmless end to end.

## 6. Heartbeat + watchdog instead of a visibility timeout

**Context.** The original rule was SQS-style: "RUNNING for longer than
`VISIBILITY_TIMEOUT` (30 s) → re-queue". Jobs may legitimately run up to 120 s.

| Option | For | Against |
|---|---|---|
| Visibility timeout | Simple | Can't tell *slow* from *dead*: every job longer than 30 s **ran twice** |
| Longer timeout | Fewer duplicates | Real crashes take that long to recover |
| Per-job heartbeat writes | Precise | One write per running job per interval |
| **Batched worker heartbeat + watchdog (chosen)** | Distinguishes slow from dead; one UPDATE per *worker* per interval | Slightly more moving parts |

**Decision.** Each worker updates `heartbeat_at` for all its running jobs in
one statement every 10 s, using the **database clock**. The scheduler leader's
watchdog recovers RUNNING jobs whose heartbeat is older than 30 s, using
`FOR UPDATE SKIP LOCKED`. A crash counts as an attempt, so a poison job ends
in the DLQ instead of looping.

**Why.** Measured with default settings: a **45 s job ran exactly once**, and
a hard-killed worker's job was recovered in **40.6–43.2 s** (worst case about
45 s) and finished by another worker
([RESULTS §1.1–1.2](RESULTS.md#1-correctness-under-failure)).
The database clock makes it immune to clock skew between hosts.

**When I'd change it.** If recovery had to be faster, I'd shorten the interval
and timeout (fast settings measured 4.3–4.8 s), trading more heartbeat writes.

## 7. Leader election with ownership-checked Lua scripts

**Context.** Several scheduler instances run for availability; exactly one
may create executions and run recovery.

| Option | For | Against |
|---|---|---|
| `SET NX EX` + renew with `SET XX` + `GET`/`DEL` release (original) | Simple | Renew could **overwrite another instance's lock**; release could **delete** a lock another instance had just taken: two leaders |
| Redlock (5 Redis nodes) | Survives a Redis node loss | Complex; its safety under clock drift and pauses is disputed |
| etcd / ZooKeeper / Postgres advisory lock | Strong consensus | Another system to run (etcd/ZK), or ties leadership to one DB connection |
| **Lua scripts that compare the owner before acting (chosen)** | Atomic check-and-act; leadership resumes immediately after a Redis blip | Still a single Redis; a leader paused past the TTL can briefly overlap |

**Decision.** Acquire (free *or already mine*), renew (only if mine) and
release (only if mine) are each one Lua script. TTL 30 s; standbys retry every 5 s.

**Why.** Measured: **0** moments with two leaders across **170** samples
(including a Redis pause and a leader crash); resume after the Redis blip
within one 0.2 s poll (the old code took 34 s); failover **34.4 s**
([RESULTS §1.5](RESULTS.md#15-never-two-scheduler-leaders)).
Any brief overlap from a long pause is harmless because schedules are
claimed with `SKIP LOCKED` and executions are fenced.

**When I'd change it.** With Redis replicated (Sentinel), or for stronger
guarantees, I'd move leadership to etcd/Kubernetes leases and add fencing
tokens to the scheduler's writes.

## 8. `FOR UPDATE SKIP LOCKED` for claiming schedules

**Context.** Due schedules must become exactly one execution each, even if
two schedulers briefly overlap.

**Options.** Application-level locks (racy); plain `FOR UPDATE` (instances
wait for each other); **`FOR UPDATE SKIP LOCKED` (chosen)**: each instance
takes the rows nobody holds and skips the rest.

**Why.** Database-level safety that doesn't depend on leader election being
perfect. The watchdog uses the same pattern for stale RUNNING rows.

**When I'd change it.** If schedule volume outgrew one Postgres primary, I'd
partition schedules by hash across scheduler shards
([SCALING.md](SCALING.md)).

## 9. Backpressure holds back new work only

**Context.** When the ready queues grow past a threshold (1,000 WARN, 5,000
CRITICAL), the scheduler should stop adding work. The original code skipped
the *whole* scheduler cycle.

| Option | For | Against |
|---|---|---|
| Skip the whole cycle (original) | Simple | Also stopped the watchdog, retry promotion, orphan recovery and webhooks, exactly when workers might be crashing |
| Reject at the API (429) | Protects everything upstream | Scheduled jobs don't come from the API |
| **Gate only "create new executions" (chosen)** | Overload stops growing; recovery keeps working | Due schedules run late during overload |

**Why.** Measured: with the queue above CRITICAL, a dead worker's job was
still recovered **1.0 s** after the scheduler started, and **0** new
executions were created until the queue drained
([RESULTS §1.6](RESULTS.md#16-overload-holds-back-new-work-not-recovery)).

**When I'd change it.** With multiple tenants I'd add per-tenant quotas so one
tenant's backlog can't delay everyone.

## 10. PostgreSQL instead of MongoDB

**Context.** Users → jobs → schedules → executions → events/DLQ is relational,
and state transitions must be atomic.

**Why PostgreSQL.** ACID transactions (status, events and DLQ row in one
commit); row locks with `SKIP LOCKED`; partial indexes (the watchdog's index
holds only RUNNING rows); `CREATE INDEX CONCURRENTLY` for zero-downtime
migrations; JSON columns where the shape varies (payloads, results).

**When I'd change it.** At very large execution volumes I'd partition the
`executions` table by time, archive old rows, and add read replicas before
considering a different database.

## 11. Keyset (cursor) pagination instead of OFFSET + COUNT

**Context.** Lists (jobs, executions, DLQ, audit log, webhook deliveries)
get large: retention keeps 30 days of executions (millions of rows at scale)
and 90 days of DLQ entries, and jobs and the audit log are never pruned.

| Option | For | Against |
|---|---|---|
| `OFFSET` + `COUNT(*)` (original) | Page numbers, totals | Cost grows with depth (`OFFSET` reads and discards every earlier row); `COUNT(*)` on every request; rows shift while paging (duplicates and skips) |
| **Keyset on `id` with opaque cursors (chosen)** | Constant cost per page; stable under inserts and deletes | No "jump to page N" and no total (totals come from the stats endpoints) |

**Why.** Measured with 50,000 rows: a deep page reads **21 rows** with keyset
vs **49,980** with OFFSET; API latency first page 7.9 ms vs deep page 8.9 ms
([RESULTS §2.5](RESULTS.md#25-deep-pagination)). Cursors are validated and
scoped to their list, so a tampered cursor is a `400`, never a data leak.

**When I'd change it.** If users needed sorting by another column, I'd extend
the cursor (today it holds only the last `id`) to `(sort_column, id)` with a
matching composite index.

## 12. FastAPI + Pydantic

**Why.** Native async (fits the async database driver), request validation
and response models from one type definition, generated OpenAPI docs, and
WebSocket support. Explicit response models also keep internal fields
(`worker_id`, `lease_token`) out of every response.

**Instead of.** Django REST (heavier; async later and less idiomatic) or
Flask (no built-in validation or async).

**When I'd change it.** For a large admin-heavy product with many CRUD
screens, Django's admin and ORM ecosystem could win.

## 13. Async API, synchronous workers

**Context.** The API waits on I/O; workers run blocking job code (HTTP calls,
computation) with a hard timeout.

**Decision.** The API uses async SQLAlchemy + asyncpg. The scheduler and
workers use sync SQLAlchemy and a thread pool, one session per thread.

**Why.** Mixing threads and an event loop in workers invites subtle bugs
(loop affinity, shared sessions), and job code is blocking anyway. The one
place CPU-bound work slipped onto the API's event loop (bcrypt in
login/register) was **found by the load test and fixed** by moving it to a
thread: p95 **970 → 43 ms** ([RESULTS §2.1](RESULTS.md#21-a-bug-found-by-load-testing-and-fixed)).

**When I'd change it.** For I/O-only jobs at very high concurrency, I'd use
an async worker. Threads cap concurrency at `MAX_WORKERS` per process.

## 14. JWT access tokens instead of server sessions

**Decision.** HS256 JWT, 24 h lifetime, sent as a Bearer token; bcrypt
(cost 12) for passwords.

**Why.** Stateless: any API process can verify a request without a session
store, which suits horizontal scaling.

**Revocation without giving up statelessness (added later).** Each user row
has a `token_version`; a token carries the version it was issued with. Sign
Out and an admin "revoke tokens" action bump it, and every request and
WebSocket connect rejects a mismatch. The API already loads the user row on
every request, so this costs no extra query and needs no Redis denylist (which
would make authentication depend on Redis, and lose revocations if Redis lost
its data).

**Trade-offs I accept, and would fix next.**
- **Revocation is per user, not per session:** signing out signs out every device. Fix: a session table if per-device sign-out is needed.
- **No refresh tokens:** an unnoticed stolen token stays valid for up to 24 h. Fix: short-lived access tokens + refresh tokens.
- **The token is stored in `localStorage`**, so an XSS bug could read it. React escapes output, and results and timelines render as plain text, which limits XSS risk. Fix: an httpOnly cookie with CSRF protection.

## 15. SSRF guard checked at send time, with DNS pinning

**Context.** Users supply URLs that our servers fetch (HTTP jobs, webhooks)
from inside our network. The original check covered only webhook URLs, and
only as text.

| Option | For | Against |
|---|---|---|
| Validate the URL text at creation (original) | Fast feedback | Misses hostnames that resolve to private IPs, odd IP notations (`127.1`, `2130706433`) and rows created before the check |
| Resolve DNS at creation | Catches more | DNS can change after creation (rebinding) |
| **Static check at creation + DNS check at send time + connect to the vetted IP (chosen)** | Closes rebinding; covers old rows; redirects can't bounce inside | One DNS lookup per request; a proxy would bypass pinning, so the HTTP client ignores proxy environment variables |

**Why.** Measured: **24/24** internal URLs rejected at the API, **4/4** rows
that bypassed the API refused at send time (including a public hostname
resolving to 127.0.0.1), and the internal service was reached **0** times
([RESULTS §3.1](RESULTS.md#31-ssrf-user-urls-cant-reach-internal-addresses)).
A blocked URL is a permanent failure: no retries, straight to the DLQ.

**When I'd change it.** In a real deployment I'd *also* block egress to
private ranges at the network level (defence in depth); the app-level guard
is the part this codebase can own and test.

## 16. gunicorn + multi-process Prometheus metrics

**Context.** One Python API process uses one CPU core, so production runs
several; but then in-process metrics break, because each scrape is answered
by whichever process gets it and shows only that process's numbers.

| Option | For | Against |
|---|---|---|
| `uvicorn --workers N` | One command | No hook to clean up a dead process's metric files |
| **gunicorn with uvicorn workers + `PROMETHEUS_MULTIPROC_DIR` (chosen)** | Process management, respawn, a `child_exit` hook to mark dead processes; every scrape aggregates all processes | One more config file |

**Why.** Measured: after killing one gunicorn worker mid-run, **40/40**
follow-up requests succeeded and pool capacity was still reported correctly
([RESULTS §2.4](RESULTS.md#24-database-connection-budget)).

**When I'd change it.** On Kubernetes I'd run one process per pod and let the
platform scale pods, so no multi-process metrics are needed.

## 17. Prometheus for metrics

**Why.** Pull-based, the de-facto standard, works with Grafana and
Alertmanager, cheap counters and histograms. 44 metrics, including
connection-pool health (in use, capacity, checkout wait, timeouts), plus 4
alert rules (`monitoring/alerts.yml`).

**Instead of.** StatsD (push, no labels) or a vendor agent (lock-in).

**When I'd change it.** I'd add OpenTelemetry tracing across API → queue →
worker; trace IDs are already propagated in logs and executions.

## 18. React + TanStack Query, no global store

**Why.** Almost all state is server state. TanStack Query handles caching,
refetching, cancellation and pagination; WebSocket pushes simply invalidate
queries. Auth and theme are the only client state (React context). TanStack
Table is headless, so tables stay plain Tailwind markup.

**Instead of.** Redux/Zustand: a second copy of server data to keep in sync.

**When I'd change it.** If the UI grew complex client-only workflows
(multi-step editors, offline), I'd add a small client store for those.

## 19. Exact dependency pinning

**Context.** `requirements.txt` used `>=` ranges. CI installed the newest
`croniter` (7.0), local development had 6.0, and a test failed **only in CI**:
the new version followed standard cron semantics for an edge case
(`0 0 30 2 mon` fires on Mondays in February).

**Decision.** Pin every direct dependency exactly in `requirements.txt`, and
every indirect one in `constraints.txt`. CI, Docker and local development
install `-r requirements.txt -c constraints.txt`. Upgrades are deliberate:
bump, run the full suite and smoke test, then commit.

**Why.** Identical versions everywhere: a test result means the same thing
on every machine.

**When I'd change it.** With a team, I'd automate upgrade pull requests
(Renovate/Dependabot) gated by CI, keeping exact pins.

## 20. Measure it for real, not only unit-test it

**Context.** Unit tests mock the network, the browser and nginx. Several bugs
lived exactly there.

**Decision.** Back every important claim with a reproducible experiment on
real processes and fresh containers ([`experiments/`](../experiments/)), plus
an end-to-end smoke test through nginx and a screenshot run in a real browser.

**Why.** This found **8 real bugs** that unit tests could not see. Among them:
- bcrypt blocking the event loop;
- the DLQ page broken behind nginx;
- the dashboard's metrics proxy pointing at the wrong host;
- a load test that could never have produced its published numbers.

Each now has a regression test ([RESULTS §5](RESULTS.md#5-bugs-found-by-this-verification-work)).

**When I'd change it.** Never the principle. At scale, the experiments would
become continuous: load tests in CI and chaos tests in staging.
