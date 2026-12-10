# Scaling

How far the current design goes, what breaks first as load grows, and what
to change at each step. The baseline numbers are **measured** (see
[RESULTS.md](RESULTS.md)). Everything about larger tiers is an **estimate**
derived from the code and those measurements, and is labelled as one.

---

## 1. Measured baseline

Production-like Docker Compose stack on one laptop (16 logical CPUs): API
under gunicorn with 2 processes, 1 worker process (10 threads), 1 scheduler,
Postgres 16, Redis 7.

| What | Number | Source |
|---|---|---|
| API capacity | **~200 req/s**, 0 errors in 11,929 requests; this is the saturation point of 2 API processes (latency then rises on every endpoint, including `/health`) | RESULTS §2.3 |
| API latency at realistic load | 50 users: **p50 14 ms, p95 43 ms**; per-endpoint p99 25–84 ms (excluding bcrypt-bound registration) | RESULTS §2.2 |
| DB connection budget | **41 of Postgres' 100**: API 2 × (5 + 5) = 20, worker 12 + 5 = 17, scheduler 2 + 2 = 4; **0** checkout timeouts under both load profiles | RESULTS §2.4 |
| Deep pagination | A page ~50,000 rows deep reads **21 rows** (keyset), same cost as page 1 | RESULTS §2.5 |
| Crash recovery | Watchdog recovers a dead worker's job in **40–43 s** (defaults) | RESULTS §1.1 |

**Not measured yet:** end-to-end **job** throughput (executions per second
through scheduler → queue → worker → Postgres). The tier estimates below are
built from the per-job costs in §2; a scheduler/worker throughput experiment
is the first thing to add before acting on them (§6).

---

## 2. What one job costs

Counted from the code (`scheduler/scheduler.py`, `worker/worker.py`):

| Resource | Per successful execution |
|---|---|
| Postgres write transactions | **~3**: the scheduler creates the execution; the worker marks it RUNNING; the worker records the outcome (status, result and events in one commit, after re-checking its lease under a row lock) |
| Rows written | 1 `executions` row + ~3 `execution_events` rows (+ 1 `webhook_deliveries` row if the job has a webhook) |
| Redis | ~10 cheap operations: enqueue, claim (`RPOPLPUSH`), remove from processing, per-job rate-limit window, circuit-breaker state, a pub/sub message for the live UI |
| Worker thread | Held for the job's duration (HTTP jobs: the target's latency; math/string jobs: milliseconds) |
| Background | Heartbeats are **one batched UPDATE per worker process every 10 s**, not per job; the watchdog runs every 15 s on the leader |

So a worker process with `MAX_WORKERS=10` threads running HTTP jobs that take
~300 ms can complete about **10 / 0.3 ≈ 30 jobs/s** (arithmetic, not
measured). Postgres would see ~90 write transactions/s from that, which is
small for a single instance.

**The traffic shape matters more than the daily total.** Cron users pick round
times: `0 * * * *`, `0 0 * * *`. Due schedules get 0–5 s of jitter, so 10,000
schedules set for midnight arrive as ~2,000 executions/s for 5 s, against an
average of a few per second. **Peaks, not averages, size the system.**

---

## 3. Tiers

Average rates: 50K jobs/day ≈ **0.6/s**, 500K/day ≈ **6/s**, 1M/day ≈ **12/s**.

### Tier 1: up to ~50K jobs/day (today's design, more processes)

**Changes**
- 2–3 worker processes (more threads per process if jobs are I/O-bound).
- A second scheduler instance as a **standby**. Leader election already handles it; it shortens nothing in normal operation but removes the single scheduler process as a point of failure (failover ~34 s, measured).
- Redis with AOF persistence (already the production setting). Postgres with daily backups + point-in-time recovery.

**What breaks first: the Postgres connection budget.** Each worker process
opens up to 17 connections. With API 20 + scheduler 4 + one worker 17 = 41,
three more worker processes reach 92 of 100; **the fourth would exceed
Postgres' default limit**, and new connections would fail. Either lower
`DB_POOL_SIZE` per worker, raise `max_connections` (each connection costs
Postgres memory), or move on to PgBouncer (Tier 2). The
`DBConnectionBudgetExceeded` alert fires before the limit is reached.

### Tier 2: up to ~500K jobs/day

**Changes**
- **PgBouncer** in transaction mode in front of Postgres: many app connections share a small number of server connections, so workers and API processes scale independently of `max_connections`.
- 10–20 worker processes; API scaled out behind a load balancer (it is stateless: 2 processes handle ~200 req/s, so roughly one process per 100 req/s of UI/API traffic).
- **Redis Sentinel** (a primary, a replica, 3 sentinels) so a Redis failure is a short failover instead of an outage of queueing.
- A **read replica** for the stats/SLO/history endpoints, so dashboards don't compete with job writes.
- Alerts on table size and on `retention_deleted_total` stalling.

**What breaks first: the single scheduler leader at round-hour peaks (estimate).**
One leader creates every execution, 100 due schedules per batch, one batch
per cycle. Average load (6/s) is trivial, but if thousands of schedules share
`0 * * * *`, executions start late by however long the leader takes to work
through the backlog. `schedule_delay_seconds` (stored on every execution) and
the timeliness SLO (99.9% start within 30 s) measure exactly this. Fixes, in
order:
1. Bigger batches and a bulk `INSERT` for the executions of one batch.
2. **Shard the leader:** N leader locks, each owning `schedule_id % N`. Claiming already uses `FOR UPDATE SKIP LOCKED`, so shards can't double-claim.
3. Spread round-time schedules (wider jitter for `@hourly`/`@daily`, with users' consent).

**Also watch:** `execution_events` is the biggest table (~3 rows per run). At
500K jobs/day with 30-day retention it holds ~45M rows; the retention job
deletes ~1.5M rows/day in small batches, which is fine but creates
autovacuum work. Monitor dead tuples and vacuum lag.

### Tier 3: 1M+ jobs/day

**Changes**
- **Partition `executions` and `execution_events` by time** (monthly, on `created_at`). Retention becomes `DROP PARTITION`, which is instant and leaves no dead tuples, instead of deleting rows. Caveat: Postgres requires unique constraints on a partitioned table to include the partition key, so the global uniqueness of `execution_id` (a UUID) would be enforced as `(execution_id, created_at)`, or the UUID's uniqueness accepted as sufficient.
- **Denormalise `user_id` onto `executions`.** Today "my executions" joins through `jobs`. Fine at current scale, but a direct `(user_id, id)` index makes the per-user lists and stats a single index range scan, and it is the natural shard key later.
- Sharded scheduler leaders (Tier 2, step 2) as the default.
- **Redis Cluster** only if one Redis node's memory or CPU becomes the limit. That is unlikely here, because queue items are small and a single Redis handles ~100K simple operations/s, versus ~10 per job. In a Cluster, the Lua scripts that touch several keys (delay-queue promotion touches the delayed and ready queues of one priority) need those keys in one hash slot, via hash tags (e.g. renaming `queue:delayed:high` to `queue:{high}:delayed`).

**What breaks first: retention throughput (by configuration).** One
retention pass deletes at most 50 batches × 1,000 = **50,000 executions per
hour, ~1.2M per day**. Above that, deletes fall behind and the table grows
again. Raising the batch limits buys time; time partitioning (above) is the
real fix.

**Not needed at 1M/day:** sharding Postgres by `user_id` (e.g. Citus). ~12
executions/s average and a few hundred per second at peak is within what one
well-sized Postgres handles once connections are pooled and history is
partitioned. Sharding adds cross-shard queries (admin stats, the DLQ) and
operational cost; I would only do it when a single primary's write throughput
or storage is the measured limit, likely at tens of millions of jobs/day.

---

## 4. Storage (estimate)

Rough per-execution footprint: the `executions` row, ~3 event rows and their
index entries, about **1.5–3 KB**, more when large results are stored (capped
at 16 KB). Verify against real data with `pg_total_relation_size` before
sizing disks.

| Tier | Rows kept (30-day retention) | Approx. size |
|---|---|---|
| 50K/day | 1.5M executions, ~4.5M events | ~2–5 GB |
| 500K/day | 15M executions, ~45M events | ~25–45 GB |
| 1M/day | 30M executions, ~90M events | ~45–90 GB |

Without the retention job (added after the failure analysis, see
[FAILURES.md](FAILURES.md) deep dive 7) these would grow without limit.

---

## 5. Cost (rough, December 2026)

Approximate list prices from public pricing pages and price trackers, checked
in December 2026. **They vary by region, VAT and date: re-check before relying
on them.** Compute only; backups, bandwidth and monitoring are extra.

| Setup | What | ~Monthly |
|---|---|---|
| Dev | Docker Compose on a laptop | $0 |
| Small (Tier 1), self-managed | One VPS with 4 vCPU / 8 GB (e.g. Hetzner CX32-class) running the whole Compose stack | ~$7–15 |
| Small (Tier 1), managed data | Two small app VMs + managed Postgres (1–2 GB) + managed Redis/Valkey (1 GB), e.g. DigitalOcean | ~$50–80 |
| Medium (Tier 2) | Managed Postgres with a standby (4 GB) + a read replica, managed Redis with failover, 3–4 app VMs | ~$250–400 |
| Large (Tier 3) | AWS-class: RDS Postgres Multi-AZ (larger instance class), ElastiCache with a replica, autoscaled workers | ~$700+ |

Reference points (on-demand list prices, us-east-1 or equivalent):
AWS RDS PostgreSQL `db.t4g.small` ~$0.032/h (~$23/month single-AZ; Multi-AZ
roughly doubles it); DigitalOcean managed Postgres from ~$15/month (1 GB) and
managed Valkey from ~$15/month; Hetzner CX-line VPS from a few euros a month.

**Takeaway:** at Tier 1 the cheapest reliable option is one VPS plus managed
Postgres. Paying for managed Postgres first buys backups and failover, the
parts that are hard to run well yourself.

---

## 6. Before scaling, measure

The order I would work in:
1. **Add a throughput experiment:** N worker processes × M threads, cron load concentrated at a round minute; record executions/s, `schedule_delay_seconds` p99, Postgres transactions/s and connection use. This turns the Tier 2 estimate (scheduler leader at peaks) into a number.
2. **Measure storage per execution** on real data (`pg_total_relation_size`) and correct §4.
3. Then apply the tier changes in order: connection pooling, scheduler sharding, partitioning. Each one fixes the bottleneck the measurement shows, not a guessed one.

**Sources for prices:**
[Hetzner Cloud](https://www.hetzner.com/cloud/) ·
[AWS RDS pricing](https://aws.amazon.com/rds/postgresql/pricing/) ·
[DigitalOcean managed databases](https://www.digitalocean.com/pricing/managed-databases)
