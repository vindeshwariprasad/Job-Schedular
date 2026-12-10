# Results

Every number about this project lives here, and only here. Other documents
quote this page. Each result says **what was achieved**, **how**, **under which
setup**, **where the evidence is**, and **how to reproduce it**.

- **Measured:** 2026-12-11 (UTC 2026-12-10 19:00–20:30), code at commit `d859411` plus the fixes in [§5](#5-bugs-found-by-this-verification-work).
- **Machine:** a Windows 11 laptop, 16 logical CPUs, Docker Desktop (7.6 GB RAM for containers). **Not** a production server: absolute timings will differ on other hardware; the comparisons and guarantees won't.
- **Raw data:** [`experiments/results/*.json`](../experiments/results/) (checks, numbers, settings, commit, machine) and [`SUMMARY.md`](../experiments/results/SUMMARY.md).
- **Reproduce everything:** `python experiments/run_all.py` (about 15 minutes; needs Docker). See [`experiments/README.md`](../experiments/README.md).

## Headline numbers

| Area | Result |
|---|---|
| Crash recovery | A worker killed mid-job → job recovered and finished by another worker in **40.6–43.2 s** with default settings (worst case ~45 s), **4.3–4.8 s** with fast settings |
| No duplicate runs | A **45 s job ran exactly once** with the default 30 s timeout; the old rule re-queued any job running longer than 30 s, so it would have run again |
| Stale workers | A worker presumed dead that finished late had its result **discarded** (1 of 1); only the current run's result was recorded |
| Leader safety | **0** moments with two scheduler leaders across **170** samples, including a Redis outage and a leader crash; failover **34.4 s** |
| Load latency | 50 users: **p95 43 ms**, 0 errors in 1,834 requests (was **p95 970 ms / p99 3.5 s** before a bug fix found by this test) |
| Capacity | **~200 requests/s** with 0 errors (11,929 requests) on 2 API processes, the saturation point on this laptop |
| Deep pagination | Page ~50,000 rows deep reads **21 rows** (keyset) instead of **49,980** (OFFSET): **0.03 ms vs 6.3 ms** |
| SSRF protection | **24/24** internal URLs rejected at the API, **4/4** at send time (incl. DNS rebinding); internal service reached **0** times |
| Access control | **36/36** unauthorized attempts refused (cross-user, role escalation, forged tokens); **0** server errors; login time no longer reveals whether a username exists (**27 vs 283 ms → 258 vs 258 ms**) |
| Test suite | **1,375** backend tests (incl. integration on real Postgres/Redis), **91%** coverage; **359** frontend tests; **167/167** live-scenario checks; smoke test **12/12** on a fresh stack |

---

## 1. Correctness under failure

### 1.1 Crashed workers: jobs are recovered, not lost
| | |
|---|---|
| **Result** | A worker hard-killed mid-job (no graceful shutdown) → the scheduler's watchdog marks the job RECOVERED and a new worker completes it. Timeline every time: `STARTED → RECOVERED → STARTED → SUCCEEDED`. |
| **Number** | **Default settings** (heartbeat 10 s, timeout 30 s, watchdog every 15 s): **40.6 / 43.2 / 43.2 s** from kill to recovery (3 trials; theoretical range ~20–45 s). **Fast settings** (1 s / 4 s / 1 s): **4.7 / 4.8 / 4.3 s**. |
| **How** | Workers write a heartbeat (one batched UPDATE per worker, database clock). The watchdog recovers RUNNING jobs whose heartbeat is older than the timeout (`FOR UPDATE SKIP LOCKED`). |
| **Evidence** | `experiments/results/watchdog_recovery_default.json`, `watchdog_recovery_fast.json` (14/14 checks each); tests `app/tests/test_watchdog.py`, `test_heartbeat.py` |
| **Reproduce** | `python experiments/watchdog_recovery.py --profile default --trials 3` |

### 1.2 Long jobs are not run twice
| | |
|---|---|
| **Result** | A healthy job that runs longer than `VISIBILITY_TIMEOUT` is **not** re-queued. |
| **Number** | **45 s job, default 30 s timeout → ran exactly once** (target called once, one STARTED event, attempt 1). Fast settings: 15 s job vs 5 s timeout → once. |
| **Before** | The old rule re-queued any job RUNNING longer than `VISIBILITY_TIMEOUT`, so long jobs ran twice (found in code review during development; the old code is not kept as a runnable experiment). |
| **How** | Liveness is judged by heartbeats, not elapsed time. |
| **Evidence** | Same files as 1.1 (part A); `app/tests/test_scheduler_recovery.py::test_long_running_job_is_left_alone` |
| **Reproduce** | `python experiments/watchdog_recovery.py --profile default --trials 1` |

### 1.3 A stale worker can't overwrite a newer result (lease fencing)
| | |
|---|---|
| **Result** | A worker that was presumed dead (here: its heartbeat interval exceeds the scheduler's timeout) finishes late. Its result is **discarded**, and the recovered run's result stands. |
| **Number** | **1/1 stale success discarded**, **1** result recorded (attempt 2), metric `worker_stale_results_total{outcome="success"} = 1`. |
| **How** | Every run gets a unique `lease_token`. Before writing a result, the worker re-reads the row under a lock and only writes if the token still matches. |
| **Evidence** | `experiments/results/lease_fencing.json` (8/8); `app/tests/test_lease_fencing.py` |
| **Reproduce** | `python experiments/lease_fencing.py` |

### 1.4 Retry waits never block a worker
| | |
|---|---|
| **Result** | A job waiting out a 40 s retry backoff doesn't occupy a worker thread, isn't run again by recovery, and retries on time. |
| **Number** | With **1** worker thread, another job ran **0.4 s** after the first one failed; the retry was promoted at **40.0 s** (configured 40 s); the failing target was called **exactly twice**. End-to-end gap between calls 42.3 s (backoff + up to 5 s idle pickup). |
| **How** | Retries wait in a Redis sorted set (`queue:delayed:*`, scored by due time); the scheduler promotes due items with an atomic Lua script using the Redis clock. |
| **Evidence** | `experiments/results/delay_queue.json` (10/10); `app/tests/test_delay_queue.py` |
| **Reproduce** | `python experiments/delay_queue.py` |

### 1.5 Never two scheduler leaders
| | |
|---|---|
| **Result** | Two scheduler processes: exactly one leads. Redis paused 10 s → the leader steps down; Redis back → leadership resumes. Leader hard-killed → the standby takes over. |
| **Number** | **0 double-leader samples out of 170** (every 0.25 s). Resume after the Redis outage: **within one 0.2 s poll** (the previous lock code took **34 s**, measured during development on 2026-12-10; not kept as a runnable experiment). Failover after a leader crash: **34.4 s** (lock TTL 30 s + standby retry 5 s). |
| **How** | Acquire, renew and release are Lua scripts that check ownership atomically. Renew can't overwrite another instance's lock; release can't delete it; acquire accepts a lock that is already ours. |
| **Evidence** | `experiments/results/leader_election.json` (6/6); `app/tests/test_leader_election.py` (incl. real-Redis tests) |
| **Reproduce** | `python experiments/leader_election.py` |

### 1.6 Overload holds back new work, not recovery
| | |
|---|---|
| **Result** | With the queue above the CRITICAL threshold, no new scheduled runs are created, but the watchdog still recovers jobs. Once the queue drains, everything runs. |
| **Number** | Dead worker's job recovered **1.0 s** after the scheduler started, while overloaded; **0** new executions created during overload; the held schedule ran after the drain; the recovered job stored its result (2+3 = **5**). |
| **How** | Backpressure gates only the "create new executions" step; delayed-retry promotion, watchdog, orphan recovery, the BLOCKED sweep and webhooks keep running. |
| **Evidence** | `experiments/results/backpressure.json` (9/9); `app/tests/test_backpressure.py` (fails if the old "skip the whole cycle" behaviour returns) |
| **Reproduce** | `python experiments/backpressure.py` |

### 1.7 Heartbeats under a long job
| | |
|---|---|
| **Number** | 8 s job, 1 s interval: **8 heartbeats**, maximum heartbeat age **0.9 s** (timeout 3 s), **0** heartbeat write failures. |
| **Evidence / reproduce** | `experiments/results/heartbeat.json` (9/9) · `python experiments/heartbeat.py` |

### 1.8 A Postgres restart loses no jobs
| | |
|---|---|
| **Result** | Postgres is restarted while jobs are queued and running. Every job still completes. A job caught mid-flight (marked RUNNING just as the connection dropped, so it can't record an outcome) keeps a stopped heartbeat and is recovered by the watchdog. |
| **Number** | **0 of 15** jobs lost across 3 restarts (all done **0–7.1 s** after Postgres was back). In an exploratory run of the same scenario, 2 of 5 jobs were caught mid-flight; the watchdog recovered both (`STARTED → RECOVERED → STARTED → SUCCEEDED`) and all 5 were done **33.4 s** after Postgres returned. Being caught is a race, so it doesn't happen every run. |
| **Worker churn (fixed)** | While the database refused connections, workers used to re-claim and re-fail jobs with no pause: **7.2 error lines/s**. Workers now stop claiming and back off (1 s → 30 s): **0.2–0.5 errors/s** in the same 10 s window. Trade-off: claiming resumes when the current backoff ends, so jobs finished **6.6–7.1 s** after Postgres returned in two of three runs. |
| **Evidence** | `experiments/results/postgres_restart.json` (5/5) |
| **Reproduce** | `python experiments/postgres_restart.py --runs 3` |

---

## 2. Performance

All load numbers: **production-like stack** (Docker Compose, API under gunicorn with 2 uvicorn worker processes, multi-process metrics, no CPU limits), Locust load generator on the same laptop, 60 s per run.

### 2.1 A bug found by load testing, and fixed
| | |
|---|---|
| **Result** | Password hashing (bcrypt, ~200 ms CPU per hash) ran **directly on the async event loop** in `register`/`login`, freezing every other request in that API process during sign-up bursts. Moved to a worker thread. |
| **Number** | 50 users, 1–2 s think time. **Before → after:** p95 **970 → 43 ms**, p99 **3,500 → 550 ms**; register p50 **3,400 → 530 ms**; other endpoints' p99 **up to 3,300 ms → 25–84 ms**. 0 errors in both runs. |
| **Evidence** | Before: `experiments/results/load_test_realistic_before_bcrypt_fix.json`. After: `load_test_realistic.json`. Regression test: `app/tests/test_auth_hashing.py` (fails on the old code with a 0.5 s event-loop stall). |
| **Reproduce** | `python experiments/load_test.py --profile realistic` (for "before", check out `d859411`) |

### 2.2 Latency at a realistic load
| | |
|---|---|
| **Number** | **1,834 requests, 0 errors**, 30.9 req/s offered; all requests **p50 14 ms, p95 43 ms, p99 550 ms**. The p99 is dominated by registration (bcrypt is slow by design); without it, per-endpoint p99 is **25–84 ms**. |
| **Note** | Closed-loop test: each user waits 1–2 s, so req/s here is the offered load, not capacity (see 2.3). |
| **Evidence** | `experiments/results/load_test_realistic.json` (11/11; per-endpoint table inside) |

### 2.3 Capacity
| | |
|---|---|
| **Number** | 150 users, no think time: **201 req/s sustained, 0 errors in 11,929 requests**; latency rises to p50 600 ms / p95 1.8 s on every endpoint (including `/health`), which shows requests queueing: **~200 req/s is the saturation point of 2 API processes on this laptop**. The load generator did not run out of CPU. |
| **Scaling lever** | Stateless API: add processes (`WEB_CONCURRENCY`) or containers; see [SCALING.md](SCALING.md). |
| **Evidence** | `experiments/results/load_test_stress.json` (11/11) |
| **Reproduce** | `python experiments/load_test.py --profile stress` |

### 2.4 Database connection budget
| | |
|---|---|
| **Number** | Pool capacity **API 20 + worker 17 + scheduler 4 = 41** connections, of Postgres' default **100** (by configuration, confirmed by the live metrics). **0** pool checkout timeouts under both load profiles. Killing one gunicorn worker mid-run: **40/40** follow-up requests OK, capacity still reported correctly (20). |
| **Evidence** | Both `load_test_*.json` files; `app/tests/test_db_pool.py`, `test_metrics_multiprocess.py` |

### 2.5 Deep pagination
| | |
|---|---|
| **Result** | Keyset (cursor) pagination: a page ~49,980 rows deep costs the same as the first page. |
| **Number** | One user with **50,000** jobs. Rows read for the deep page: **21 (keyset) vs 49,980 (OFFSET)**. Database time (median of 7 `EXPLAIN ANALYZE` runs): **0.03 ms vs 6.3 ms**. API latency (median of 15): first page **7.9 ms**, deep page **8.9 ms**. Walking 50 jobs 7 per page: every job **exactly once**, newest first. |
| **Note** | The "N× faster" ratio swings run to run (47× to 300× observed) because the keyset time is ~0.03–0.1 ms. Quote rows read and absolute times instead. |
| **Evidence** | `experiments/results/pagination.json` (12/12); `app/tests/test_pagination.py` |
| **Reproduce** | `python experiments/pagination.py` |

---

## 3. Security

### 3.1 SSRF: user URLs can't reach internal addresses
| | |
|---|---|
| **Result** | Job URLs and webhook URLs pointing at internal addresses are rejected when the job is created **and** refused when the request is sent; the connection goes to the IP that was checked (no DNS rebinding), and redirects aren't followed. |
| **Number** | **24/24** internal destinations rejected at the API (12 URLs × job URL + webhook URL: localhost forms, `127.1`, `2130706433`, `[::1]`, `[::ffff:127.0.0.1]`, `169.254.169.254`, container names, `*.internal`, credentials in the URL). **4/4** rows that bypassed the API refused by the worker, including a **public hostname that resolves to 127.0.0.1**. Each failed **at once with 0 retries** into the DLQ. An internal webhook was refused. The "internal service" received **0 requests**. Error messages never reveal the resolved IP. |
| **Evidence** | `experiments/results/ssrf_guard.json` (11/11); `app/tests/test_outbound.py` (89 tests; key ones fail if IP pinning, the redirect block or the "any private address" rule is removed) |
| **Reproduce** | `python experiments/ssrf_guard.py` |

### 3.2 Access control
| | |
|---|---|
| **Number** | **36/36** unauthorized attempts refused: 12 cross-user reads/changes/replays of another user's job, schedule, DLQ entry and webhooks; 8 admin-only endpoints as a normal user; a VIEWER trying to write; 15 bad-token cases (none, forged signature, `alg=none`, garbage, wrong scheme). The victim's data was unchanged, and **0** server errors occurred in 44 requests. |
| **Evidence** | `experiments/results/authz.json` (47/47) |
| **Reproduce** | `python experiments/authz.py` |

### 3.2a No username enumeration through login timing
| | |
|---|---|
| **Result** | A login with an unknown username now takes as long as one with a wrong password, so response time no longer reveals which usernames exist. |
| **Number** | Median of 5 logins each. **Before:** unknown user **27 ms** vs wrong password **283 ms** (a 10× tell). **After:** **258 ms vs 258 ms**. |
| **How** | An unknown username is checked against a dummy bcrypt hash, so every failed login does exactly one real bcrypt check. |
| **Evidence** | Before: `experiments/results/authz_before_timing_fix.json`. After: `authz.json`. Tests: `app/tests/test_auth_hashing.py` (fail on the old code). |

### 3.3 Tampered pagination cursors
| | |
|---|---|
| **Number** | **9/9** tampered cursor kinds (garbage, SQL in the id, negative/huge/float ids, nested objects, wrong version, another list's cursor, null bytes) → **400 INVALID_CURSOR**; another user's cursor returns only your own data. |
| **Evidence** | `experiments/results/pagination.json` |

---

## 4. Engineering quality

| Item | Number | Evidence / reproduce |
|---|---|---|
| Backend tests | **1,375 passed**, including integration tests on real Postgres 16 + Redis 7 | `pytest` (integration needs `INTEGRATION_DATABASE_URL` / `INTEGRATION_REDIS_URL`; see [TESTING.md](TESTING.md)) |
| Backend coverage | **91%** line coverage | `pytest` (coverage report on by default) |
| Frontend tests | **359** tests in 44 files (Vitest + React Testing Library); **85%** line coverage (85.5% lines, 85.6% statements) | `cd frontend && npm run test:coverage` |
| Live scenarios | **13** runs, **167/167** checks | `python experiments/run_all.py` |
| Tests proven to catch their bug | Key safety tests were verified by deliberately putting the bug back and watching them fail: SSRF IP pinning / redirects / private-address rule, backpressure gating, bcrypt on the event loop, login timing, DLQ redirect, DLQ error state, timeline wiring, dashboard worker-metrics proxy and failure states, lease fencing, event-label guard, worker DB backoff, retention safety rules, read fail-open, durable idempotency, token revocation, client IP behind proxies, canary status | [TESTING.md](TESTING.md) §3 |
| CI | **10** GitHub Actions jobs: lint, unit tests, integration tests, migration up/down/drift check, frontend lint + build, Docker build, end-to-end smoke test on Docker Compose, Python + npm security scans | `.github/workflows/ci.yml` |
| Static checks | Ruff, Bandit, ESLint: **0** errors; npm audit: **0** vulnerabilities | `make lint`, `make security` |
| Smoke test | **12/12** steps on a fresh stack: health, frontend, login, create + schedule a job, run to SUCCESS, stored result 2+3 = **5**, event timeline, metrics, the DLQ list and the dashboard's worker metrics **through the frontend's nginx** (the path that hid two bugs), cleanup | `python scripts/smoke_test.py` |
| Database migrations | **15**, single head; upgrade, drift check, one-step rollback and full round trip all clean | `make migrations-check` |
| Dependencies | All pinned exactly (`requirements.txt` + `constraints.txt`); CI, Docker and local dev install identical versions | `pip install -r requirements.txt -c constraints.txt` |

---

## 5. Bugs found by this verification work
Measuring the system for real (not only unit tests), and the failure analysis in [FAILURES.md](FAILURES.md), surfaced these. Each fix has a test that fails on the old code.

| # | Found by | Bug | Fix | Evidence |
|---|---|---|---|---|
| 1 | Load test | bcrypt (~200 ms CPU) ran on the async event loop in register/login: other requests' p99 up to 3.3 s during sign-up bursts | Hash in a worker thread | §2.1; `test_auth_hashing.py` |
| 2 | Code review during the load test | Login answered instantly for unknown usernames: timing revealed which accounts exist | Dummy-hash check | §3.2a; `test_auth_hashing.py` |
| 3 | Screenshot run (real browser + nginx) | DLQ list never loaded in Docker: `/admin/dlq` redirected to `/admin/dlq/`, and nginx dropped the port from `Host`, so the redirect pointed at the wrong port | Route answers both forms; nginx forwards `Host` with port; smoke test calls the API through nginx | `test_admin_dlq_extended.py::TestDLQListPath`; smoke step 11 |
| 4 | Screenshot run | The DLQ page showed "the DLQ is empty" when the request failed | Error state with Retry | `DLQ.test.jsx` |
| 5 | Screenshot run | The execution timeline component existed but no page rendered it | "Timeline" toggle on the Executions page | `ExecutionTable.test.jsx`, `Executions.test.jsx` |
| 6 | Screenshot run | The dashboard was mostly loading skeletons in Docker: its worker-metrics proxy pointed at `localhost:9101` (the API container itself), failed with a 500 + stack trace after ~3 s on every 5 s poll, and was reachable without login | Proxy targets the worker service; login required; 2 s timeout; clean 503; each dashboard section loads/fails on its own | `test_worker_metrics_proxy.py`, `Dashboard.test.jsx`; smoke step 12 (93 ms through nginx) |
| 7 | Screenshot review | The dashboard's "Ready — High / Medium / Low" cards always showed 0: the per-priority metric (a labelled gauge) was never parsed, and the values were never passed to the cards; the metrics tests tested a copy of the parser, not the real one | Parse the labelled gauge, pass it through; tests now import the real parser. **Verified live:** with a real backlog the cards showed High 269 / Medium 192 / Low 97 = Ready total 558 | `useMetrics.test.jsx`, `Dashboard.test.jsx` |
| 8 | Load-test rewrite | The old load test could not run against the current code, so its "62 RPS" figure was never reproducible | Rewritten load test with two profiles | §2.2–2.3 |
| 9 | Postgres restart experiment | Workers re-claimed and re-failed jobs with no pause while the database was down (7.2 errors/s) | Exponential backoff on database connection errors (1 → 30 s), reset on the first success | §1.8; `test_worker_db_backoff.py` |
| 10 | Failure analysis | With Redis down, the whole API answered 503, including read-only pages | Reads fail open (counted in `api_rate_limit_fail_open_total`); writes and login/register still fail closed | `test_rate_limit_headers.py` |
| 11 | Failure analysis (FMEA top risk) | Executions, events and DLQ rows were never deleted | Hourly batched retention (30 / 90 days) that keeps each job's latest finished run (dependencies need it) and DLQ-referenced runs | `test_retention.py` (SQLite + Postgres) |
| 12 | Failure analysis | A Redis restart without data lost idempotency keys, so a client retry could create a duplicate job | Key + body hash stored on the job, unique `(user_id, idempotency_key)` index; a concurrent duplicate returns the original job | `test_idempotency_durable.py` |
| 13 | Failure analysis | A stolen JWT could not be revoked before it expired (24 h) | Per-user token version: Sign Out revokes all of a user's tokens; admins can revoke too (audited); checked on HTTP and WebSocket | `test_token_revocation.py` |
| 14 | Writing the operations runbook | Behind the bundled nginx every login shared **one** per-IP rate-limit bucket (nginx's address): one client's failed logins could lock everyone out. Enabling proxy trust would have used a client-forgeable `X-Forwarded-For` entry | nginx appends `X-Forwarded-For`; the API trusts only the entry its own proxy added; prod sets `TRUSTED_PROXY_COUNT=1`; the audit log records the same client address. **Verified live:** bucket = nginx `172.21.0.7` before, the client after; forged headers still hit `429` | `test_client_ip.py`, `test_rate_limit_headers.py::TestXForwardedFor`, `test_token_revocation.py` (audit IP) |
| 15 | Writing the operations runbook | `/health`'s canary could never report a problem: it read a gauge that only the worker process changes, and a canary that was never processed was never counted as failed | Scheduler and worker record injection/success times in Redis; `/health` reports `healthy` / `pending` / `stale` / `failing` without changing its status code. A first version stayed `pending` forever because new canaries kept arriving; **caught by the live check**, fixed, regression-tested. **Live:** `stale` 54 s after stopping the worker (60 s threshold), `healthy` 2 s after restarting it | `test_canary_status.py`, `test_canary.py` |
| 16 | Writing the operations runbook | `make docker-prod` didn't pass `.env.prod` to Compose, so `POSTGRES_PASSWORD` was blank unless exported | Target passes `--env-file .env.prod` and stops if the file is missing | `docker compose config` with and without the file |

## 6. What these numbers do NOT claim
- **Not production traffic.** This is a portfolio project measured on a laptop; there are no real users or long-running production metrics.
- **Not a capacity guarantee.** ~200 req/s is the saturation point of 2 API processes on this specific machine.
- **Some "before" figures have no runnable artefact.** The old lock code's 34 s resume and the old double-run rule were observed during development, but the old code isn't kept as an experiment. Every "after" figure is reproducible. The bcrypt before/after has both artefacts.
- **Removed claim:** an earlier README said "62 RPS, p50 14 ms" from a load test that **cannot run** against the current code (invalid test users, an admin-only endpoint, the auth rate limit). It was never reproducible and is not used anywhere.
