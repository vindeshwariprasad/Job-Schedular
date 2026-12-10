# Failure Modes

What happens when each part of the system fails: how it's detected, what users
see, how it recovers, and whether anything is lost. Numbers come from
[RESULTS.md](RESULTS.md); the mechanisms are described in [DESIGN.md](../DESIGN.md).

**How each claim is known**
- ✅ **Measured:** a live experiment on real processes ([`experiments/`](../experiments/)).
- 🧪 **Tested:** unit/integration tests, including the chaos tests that inject Redis and database failures (`app/tests/test_chaos.py`).
- 📐 **By design:** follows from the code, not separately exercised.

---

## 1. Failure matrix

| # | Failure | Detection | User impact | Recovery | Data lost? | Known by |
|---|---|---|---|---|---|---|
| 1 | Worker crashes mid-job (kill, OOM, host loss) | Heartbeat stops; watchdog sees it older than 30 s | That job finishes ~40–45 s late | Watchdog marks RECOVERED → re-queued → another worker runs it (counts as an attempt) | No | ✅ §1.1 |
| 2 | Worker paused or partitioned, then wakes up | Same as 1 (heartbeat stale) | None | Job recovered and re-run; the late result is **discarded** by lease fencing | No | ✅ §1.3 |
| 3 | Healthy job runs longer than `VISIBILITY_TIMEOUT` | — (heartbeat keeps it alive) | None | Nothing to recover: runs **once** | No | ✅ §1.2 |
| 4 | Scheduler leader crashes | Lock TTL (30 s) expires | No new runs, retries or recovery during failover (~34 s) | Standby takes over; each overdue schedule runs once | No (overdue runs collapse into one) | ✅ §1.5 |
| 5 | Two schedulers both try to lead | Ownership-checked Lua lock | None | Only one holds the lock; `SKIP LOCKED` + fencing make any brief overlap harmless | No | ✅ §1.5 |
| 6 | Redis unreachable | `/health` → `redis: down`; worker logs; leader steps down; `api_rate_limit_fail_open_total` | **Reads keep working** (served without rate limiting); writes and login/register answer 503; no new runs; running jobs continue | Workers back off (1 → 30 s) and resume; leadership resumes at once when Redis returns | No | 🧪 + ✅ §1.5 (Redis pause) |
| 7 | Redis restarts **without** its data | Queues empty while executions are PENDING | Queued jobs delayed up to ~1 min | Orphan recovery re-queues PENDING executions; leader re-elected; idempotency keys are also stored in Postgres, so retries still return the original job | Rate-limit windows and circuit state reset | 🧪 / 📐 |
| 8 | Postgres restarts / refuses connections | `/health` → `postgres: down`; `worker_loop_errors_total{kind="database"}` | API errors; jobs paused | Workers stop claiming and back off (1 → 30 s); connections re-established automatically; runs caught mid-flight are recovered by the watchdog | No | ✅ §1.8 |
| 9 | Postgres unreachable (hangs) | Requests time out | Requests and jobs wait | Continue when it returns | No | ✅ (exploratory probe) |
| 10 | Job's target is down / 5xx | Failed runs; circuit opens after 5 failures | That job retries, then DLQ | Backoff retries; circuit HALF_OPEN probe after 30 s | No (DLQ keeps it) | 🧪 |
| 11 | Job hangs | `JOB_EXECUTION_TIMEOUT` (120 s) | That job retries | Retried; heartbeat stops for the abandoned run | No | 🧪 |
| 12 | Poison job (crashes its worker every time) | Repeated RECOVERED events | That job only | Each crash counts as an attempt → DLQ after max retries | No (DLQ) | 📐 |
| 13 | Queue overload (backlog > thresholds) | `scheduler_backpressure_active`, queue-depth metrics | New runs delayed | New work held; recovery keeps running | No | ✅ §1.6 |
| 14 | DB connection pool exhausted | `db_pool_checkout_timeouts_total` + alert | Slow/failed requests | Pool timeouts surface; budget alerts fire before Postgres' limit | No | ✅ §2.4 |
| 15 | Webhook receiver down | Delivery status RETRY/FAILED; WEBHOOK_FAILED event | Notification late or missing | 5 attempts with backoff, per-domain circuit; gives up after 6 h | Notification only | 🧪 |
| 16 | Malicious job/webhook URL (SSRF) | Rejected at creation; blocked at send time; `outbound_blocked_total` | Job fails at once to the DLQ | None needed | No | ✅ §3.1 |
| 17 | History tables grow (executions, events, DLQ) | `retention_deleted_total`, `job_dlq_total` | None while retention runs | Hourly retention on the leader: finished executions + events after 30 days, DLQ entries after 90 (each job's latest finished run and DLQ-referenced runs are kept) | Old history, by design | 🧪 (SQLite + Postgres) |
| 18 | Bad deploy: new code, old schema | One-shot `migrate` service must succeed first | Startup blocked instead of runtime errors | Fix the migration; additive changes allow rollback | No | 🧪 (CI migration checks) |
| 19 | Host clock skew | — | Schedules fire slightly early or late | Heartbeats use the DB clock, delays the Redis clock, the lock TTL lives in Redis; only due-time checks use the scheduler's clock | No | 📐 |
| 20 | Stolen JWT | — (a valid token looks normal) | Attacker acts as the user until the token expires (24 h) | User signs out (revokes every token of that user) or an admin calls `revoke-tokens`; checked on every request and WebSocket connect | — | 🧪 |

---

## 2. FMEA

Failure Mode and Effects Analysis. **Severity**, **Occurrence** and
**Detection** are engineering-judgement ratings from 1 (best) to 10 (worst);
Detection 10 means "we would not notice". **RPN = S × O × D** ranks where
effort pays off. These ratings are judgement, not measurements.

| Component | Failure mode | S | O | D | RPN | Mitigation in place | Next action |
|---|---|---|---|---|---|---|---|
| Redis | Unavailable | 6 | 3 | 2 | **36** | Health check, worker backoff, leader steps down, Postgres is the source of truth; reads fail open | Redis Sentinel |
| Redis | Data loss on restart | 4 | 3 | 5 | **60** | Orphan recovery re-queues PENDING; idempotency keys also in Postgres; AOF persistence in production | Alert on "PENDING but in no queue" |
| Worker | Crash mid-job | 6 | 4 | 2 | **48** | Heartbeat + watchdog, crash counts as an attempt | — |
| Worker | Alive but presumed dead | 7 | 2 | 3 | **42** | Lease fencing | — |
| Scheduler | Leader crash | 5 | 3 | 2 | **30** | Standby + 30 s lock TTL | Shorter TTL if failover must be faster |
| Scheduler | Split brain | 9 | 1 | 3 | **27** | Lua ownership checks, `SKIP LOCKED`, fencing | Fencing tokens on scheduler writes (with etcd/K8s leases) |
| Postgres | Restart / unavailable | 9 | 2 | 2 | **36** | Reconnect, worker backoff on DB errors, watchdog for mid-flight runs | Replica + failover |
| Postgres | Table growth (executions, events, DLQ) | 4 | 3 | 4 | **48** | Hourly batched retention (30 / 90 days), `retention_deleted_total`; keyset pagination | Table-size alert; time-partitioned `executions` at scale ([SCALING.md](SCALING.md)) |
| External targets | Down / slow | 4 | 7 | 2 | **56** | Retries, backoff, circuit breaker, timeouts, DLQ | Per-tenant retry budgets |
| Webhooks | Receiver down | 3 | 6 | 4 | **72** | Retries, circuit, 6 h max age | Alert on webhook failure rate |
| Security | SSRF via user URL | 10 | 3 | 2 | **60** | Creation + send-time checks, DNS pinning, no redirects | Network egress policy (defence in depth) |
| Auth | Stolen JWT | 6 | 2 | 8 | **96** | 24 h expiry, HTTPS, revocation (sign out / admin) via a per-user token version | Short-lived access + refresh tokens; httpOnly cookie; alert on unusual logins |
| Platform | Overload | 6 | 4 | 2 | **48** | Backpressure that keeps recovery running | Per-tenant quotas |
| Ops | Bad migration | 8 | 2 | 2 | **32** | `migrate` gate, additive migrations, CI round trip | — |

**Highest risks today:** a stolen token (96: it can now be revoked, but
nothing *detects* the theft) and webhook receivers being down (72). Unbounded
table growth (was 168, the top item) and token revocation (was 128) have been
fixed: see deep dive 7 and the stolen-JWT row above.

---

## 3. Deep dives

### Deep dive 1: a worker crashes mid-job ✅
**Scenario.** A worker is killed (`SIGKILL`, OOM, host loss) while executing
a job. Nothing is cleaned up: the row stays RUNNING and the item stays in the
`processing` list.

**What happens.**
1. The dead worker's heartbeats stop.
2. On the scheduler leader, the watchdog (every 15 s) selects RUNNING rows whose `heartbeat_at` is older than 30 s, using `FOR UPDATE SKIP LOCKED`.
3. For each: `attempt + 1`, lease cleared, event RECOVERED, status PENDING (or DLQ if retries are exhausted). Committed in one transaction per batch.
4. After the commit, the dead worker's claim is removed from `processing` and the job is pushed back to its priority queue.
5. Another worker runs it: `STARTED → RECOVERED → STARTED → SUCCEEDED`.

**Measured.** Default settings: recovered **40.6 / 43.2 / 43.2 s** after the
kill (theoretical range ~20–45 s, depending on when the last heartbeat
landed). Fast settings (1 s / 4 s / 1 s): **4.3–4.8 s**. Every recovered job
completed on a different worker.

**Why not just a timeout?** The old rule re-queued any job running longer
than 30 s, so slow jobs ran twice. Heartbeats tell *slow* apart from *dead*:
a 45 s job ran **exactly once**.

**Evidence.** `experiments/watchdog_recovery.py`; `test_watchdog.py`, `test_heartbeat.py`.

### Deep dive 2: a worker is presumed dead but is still alive ✅
**Scenario.** A worker stalls (long GC pause, network partition, frozen VM)
past the heartbeat timeout, then wakes up and finishes the job.

**What happens.** By then the watchdog has recovered the job and another
worker owns it with a new lease. When the stalled worker tries to record its
result, it re-reads the row under a lock, sees the lease no longer matches,
**discards its result**, and increments `worker_stale_results_total`.

**Measured.** 1 of 1 stale success discarded; exactly one result recorded,
from the current run.

**What fencing can't do.** If the stalled worker's job had *already* called
an external API, that call happened. Fencing protects our state, not the
outside world; that's why delivery is at-least-once and targets should be
idempotent.

**Evidence.** `experiments/lease_fencing.py`; `test_lease_fencing.py`.

### Deep dive 3: two schedulers, a Redis blip, a leader crash ✅
**Scenario.** Two scheduler instances run. Redis becomes unreachable for 10 s,
then the leader is hard-killed.

**What happens.**
- **Redis pause:** the leader can't renew, so it **steps down** rather than guess. When Redis returns, the acquire script sees the lock is still its own and resumes immediately; the old code waited out the TTL (34 s).
- **Leader crash:** the lock isn't released; the standby acquires it once the 30 s TTL expires (it retries every 5 s).
- **Throughout:** renew and release are ownership-checked Lua scripts, so neither instance can overwrite or delete the other's lock.

**Measured.** **0** double-leader samples out of 170 (every 0.25 s); resume
after the blip within one 0.2 s poll; failover **34.4 s**.

**Residual risk.** A leader that freezes past the TTL and wakes up could act
for one cycle before its renew fails. That's harmless: schedules are claimed
with `SKIP LOCKED` and executions are fenced.

**Evidence.** `experiments/leader_election.py`; `test_leader_election.py` (incl. real-Redis tests), `test_chaos.py`.

### Deep dive 4: Redis goes down, or restarts empty 🧪 📐
**While Redis is unreachable:**
- **API:** reads (`GET`/`HEAD`/`OPTIONS`) **fail open**: they are served without rate limiting, logged, and counted in `api_rate_limit_fail_open_total`, so dashboards and lists keep working. Writes and login/register **fail closed** with **503 SERVICE_UNAVAILABLE**: a write would need Redis to enqueue anyway, and login must never lose its brute-force limit. `/health` keeps working and reports `redis: down`.
- **Scheduler:** the leader can't renew its lock, so it steps down: no new runs, promotions or recovery until Redis is back.
- **Workers:** the claim loop backs off exponentially (1 s → 30 s) instead of crashing. Jobs already running continue, since they need only Postgres, and record their results.
- **Nothing is lost:** Postgres holds every execution.

**If Redis comes back empty** (dev Redis has no persistence; production uses AOF):
- Ready, processing and delayed queues are gone. **Orphan recovery** re-queues every PENDING execution that is in no queue and older than `VISIBILITY_TIMEOUT`, so they run within about a minute.
- RUNNING jobs are unaffected (their heartbeats live in Postgres).
- Leadership is re-acquired.
- **Lost for good:** rate-limit windows and circuit-breaker state (they restart from zero).
- **Idempotency keys survive:** Redis is only the fast path. Each job also stores its key and a hash of the request body, with a unique `(user_id, idempotency_key)` index in Postgres, so a client retrying `POST /jobs` gets the original job back (or 422 if the body differs). Two concurrent retries can't both insert: the loser hits the unique index and returns the winner's job.

**Evidence.** `test_rate_limit_headers.py` (reads open, writes and login closed), `test_idempotency_durable.py` (Redis restarted empty or down: no duplicate job), `test_chaos.py` (Redis failing during rate limiting, retries, cleanup and leader election), orphan-recovery tests in `test_scheduler_recovery.py`; the Redis pause in `experiments/leader_election.py`.

### Deep dive 5: Postgres restarts ✅
**Scenario.** Postgres restarts while jobs are queued and running.

**What happens.**
- **API:** requests that need the database fail during the restart; `/health` reports `postgres: down`. Connection pools re-establish connections automatically afterwards.
- **Workers:** a claimed job whose database work fails is pushed back to the queue, and the worker **stops claiming** for an exponential backoff (1 s → 30 s; the first success resets it).
- **The tricky case:** a job marked RUNNING just before the connection dropped. Its worker can't record an outcome, its heartbeat stops, and the duplicate queue entry is correctly skipped because the row says RUNNING. **The watchdog recovers it**, like a crash.
- **Scheduler:** its cycle fails and retries with backoff; it picks up where it left off.

**Measured.** **0 of 15** jobs lost across 3 restarts. In an exploratory run,
2 of 5 jobs were caught mid-flight; the watchdog recovered both and all 5 were
done **33.4 s** after Postgres returned.

**Fixed: error churn.** Before, the worker re-claimed and re-failed the same
jobs with no pause: **7.2 error lines per second** (measured). With the backoff
it is **0.2–0.5 per second** over the same 10 s window, and the one-time
message "Database unreachable; pausing job claims" says what is happening.
**Trade-off:** after Postgres returns, claiming resumes when the current
backoff ends, so jobs finished **6.6–7.1 s** after the restart in two of three
runs (0 s in the third). The 30 s cap bounds that delay in a long outage.

**If Postgres just hangs** (partition): requests and worker threads wait; in
an exploratory probe, all queued jobs completed once it returned.

**Evidence.** `experiments/postgres_restart.py`.

### Deep dive 6: queue overload ✅
**Scenario.** The ready queues grow past the thresholds (WARN 1,000; CRITICAL
5,000), for example because workers are crashing or a big batch was scheduled.

**What happens.** The scheduler stops creating *new* executions, but still
runs everything that moves existing work forward: delayed-retry promotion,
the watchdog, orphan recovery, the BLOCKED sweep and webhooks. The old
behaviour skipped all of it, so overload disabled recovery exactly when
workers were most likely failing. The pause between cycles is capped so the
watchdog is never late.

**Measured.** With the queue above CRITICAL, a dead worker's job was
recovered **1.0 s** after the scheduler started; **0** new executions were
created while overloaded; after the queue drained, the held schedule ran.

**Evidence.** `experiments/backpressure.py`; `test_backpressure.py`.

### Deep dive 7: history tables grow 🧪
**Scenario.** Every run adds rows to `executions` and `execution_events`, and
failures accumulate in `dead_letter_jobs`. Without cleanup, tables, indexes,
backups and stats queries grow forever (this was the FMEA's top item, RPN 168).

**What happens now.** The scheduler leader runs a retention pass every
`RETENTION_INTERVAL` (1 h):
1. DLQ entries older than `DLQ_RETENTION_DAYS` (90) are deleted.
2. Finished (SUCCESS/FAILED) executions whose `finished_at` is older than `EXECUTION_RETENTION_DAYS` (30) are deleted **with their events**, except:
   - **each job's latest finished execution:** dependency checks read it, so deleting it would leave child jobs BLOCKED forever;
   - **executions a DLQ entry still points to:** an admin may still inspect or replay them. Step 1 runs first, so an execution released by an expired DLQ entry is purged in the same pass.
3. Unfinished executions (PENDING, RUNNING, BLOCKED) are never touched.

Deletes run in batches of 1,000, each in its own short transaction, so no
long lock blocks claiming or heartbeats. One pass stops after 50 batches per
table and the next pass continues. A partial index on `finished_at` (terminal
rows only) and indexes on the DLQ's `failed_at` and `execution_id` keep the
lookups off full scans. A failed pass is logged
(`scheduler_loop_errors_total{stage="retention"}`) and never breaks the
scheduling cycle. Setting a value to `0` disables that rule.

**Evidence.** `test_retention.py` (15 tests on SQLite, repeated on real
Postgres in CI; each safety rule was checked by removing it and seeing a test
fail).

**Next step.** A table-size alert, and time-based partitioning of
`executions` at scale, so retention becomes "drop an old partition"
([SCALING.md](SCALING.md)).

### Deep dive 8: a malicious URL (SSRF) ✅
**Scenario.** A user creates a job or webhook pointing at an internal
address: `redis:6379`, `169.254.169.254` (cloud metadata), `127.1`, a
hostname that resolves to `127.0.0.1`, or a public URL that redirects inside.

**What happens.**
1. At creation, the text check rejects internal names, credentials in URLs and private IP literals in every notation.
2. At send time, DNS is resolved and **every** resolved address must be public.
3. The request then goes to that **exact IP**, keeping the original Host header and TLS name, so DNS can't be switched in between (rebinding). Redirects aren't followed.
4. A blocked request is a permanent failure: no retries, straight to the DLQ with reason `blocked_destination`. The error never reveals the resolved IP.

**Measured.** **24/24** internal URLs rejected at the API; **4/4** rows that
bypassed the API refused at send time, including the DNS-rebinding case; the
internal service received **0** requests.

**Defence in depth.** In production, egress to private ranges should also be
blocked at the network level; the app-level guard is the layer this code owns.

**Evidence.** `experiments/ssrf_guard.py`; `test_outbound.py` (89 tests).

---

## 4. Smaller cases

- **Job hangs.** The worker waits `JOB_EXECUTION_TIMEOUT` (120 s), then treats it as a failure and retries. Python can't kill a thread, so the abandoned run's thread lingers until its own operation ends. HTTP jobs have their own timeout (30 s by default), so in practice it ends first. Its heartbeat stops as soon as the worker gives up on it.
- **Poison job.** A job that crashes its worker every time is recovered by the watchdog each time, and each recovery counts as an attempt, so it ends in the DLQ instead of looping forever.
- **Connection pool exhaustion.** Pool sizes are budgeted (41 of Postgres' 100 connections); `db_pool_checkout_timeouts_total` and four alert rules (saturation, timeouts, slow checkouts, budget) flag it early. Under the stress test (150 users, ~200 req/s): **0** checkout timeouts.
- **Bad deploy.** The one-shot `migrate` service must succeed before any process starts, so new code never runs against an old schema. Migrations are additive (nullable columns, `CONCURRENTLY` indexes), which keeps rolling back possible. CI tests upgrade, drift, one-step rollback and a full round trip.
- **Clock skew.** Heartbeats are written and judged with the **database** clock, delays use the **Redis** clock, and the leader lock's TTL is kept by Redis. Only "is this schedule due?" uses the scheduler host's clock, so skew shifts run times slightly but can't cause double runs or false recoveries.
- **Stolen token.** Each user has a `token_version`; tokens carry the version they were issued with and are rejected (401, and WebSocket close 4001) once it changes. **Sign Out** in the UI revokes every token of that user (all devices); an admin can do the same with `POST /admin/users/{id}/revoke-tokens` (audited). The check costs nothing extra: the user row is already loaded on every request. Tokens issued before this change carry no version and count as version 0, so the deploy logged nobody out.
- **A worker restart (deploy).** On SIGTERM the worker stops claiming, finishes in-flight jobs (still heartbeating), then exits. Nothing is recovered or re-run.
