# Testing

How the Job Scheduler is tested, how to run each level, and what the tests
are known to catch. Current numbers are in [RESULTS.md](RESULTS.md) §4.

---

## 1. The levels

| Level | What | Count | Runs in | Speed |
|---|---|---|---|---|
| **Unit** (backend) | Functions, services, API endpoints with SQLite + an in-memory fake Redis | 1,309 | CI (every push) | ~3 min for the whole backend suite, incl. integration |
| **Integration** | The same code against **real PostgreSQL 16 and Redis 7**: constraints, `SKIP LOCKED`, Lua scripts, real pub/sub, retention SQL | 66 | CI (service containers) | (included above) |
| **Frontend** | Components, pages, hooks, API wrappers (Vitest + React Testing Library, jsdom) | 359 in 44 files | CI | ~1.5 min |
| **Migrations** | One head; upgrade from empty; models match migrations (no drift); downgrade one step; full round trip | 15 migrations | CI | < 1 min |
| **Smoke** | The whole deployed pipeline end to end (12 steps), through the real nginx | 1 script | CI (Docker Compose) and after every deploy | ~1 min |
| **Live experiments** | Real processes and containers under failure: kills, restarts, overload, attacks; each writes a JSON result | 13 runs, 167 checks | On demand | minutes each |

Why this shape: most logic is cheap to test at the unit level. Some things
only show up for real, though, so each level exists because it has caught
something the level below couldn't:
- **Postgres semantics:** SQLite has no `FOR UPDATE SKIP LOCKED`, and its type and timezone handling differs from Postgres.
- **Several processes:** state kept in one process isn't visible in another (§4).
- **The browser and nginx path:** the request path through nginx hid two bugs that only the smoke test exercises.

---

## 2. Running each level

**Backend unit tests** (no services needed):
```bash
pip install -r requirements.txt -c constraints.txt
make test                                   # = pytest app/tests/ -m "not integration"
pytest app/tests/test_retention.py --no-cov # one file, no coverage report (faster)
```
Coverage is on by default (`pytest.ini`, `.coveragerc`); the report prints
missing lines. Migrations, tests and the two `main.py` entry points are
excluded from coverage.

**Integration tests** need a throwaway Postgres and Redis. The fixtures
**drop and recreate every table**, so never point them at a real database:
```bash
docker run -d --rm --name js-test-pg -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=job_scheduler_test -p 15432:5432 postgres:16-alpine
docker run -d --rm --name js-test-redis -p 16379:6379 redis:7-alpine

export INTEGRATION_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:15432/job_scheduler_test
export INTEGRATION_REDIS_URL=redis://localhost:16379/0
make test-integration                       # = pytest -m integration
pytest                                      # everything: unit + integration
docker stop js-test-pg js-test-redis
```
Without these variables, integration tests are **skipped**, not failed.
Some test files run each case on both backends. For example,
`test_retention.py` runs on SQLite always and on Postgres when the URL is
set.

**Frontend:**
```bash
cd frontend
npm ci
npm test                    # vitest run
npm run test:coverage       # + coverage (v8)
npm run lint && npm run build
```

**Migrations** (against a throwaway database; it **destroys data** in `DATABASE_URL`):
```bash
make migrations-check
```

**Static and security checks:**
```bash
make lint        # ruff + eslint
make security    # bandit + npm audit
ruff check scripts experiments && bandit -r scripts experiments -c pyproject.toml
```

**Smoke test** against any running stack: see [OPERATIONS.md](OPERATIONS.md) §5.

**Live experiments** (need Docker; each starts fresh containers with a
random password and removes them afterwards):
```bash
python experiments/run_all.py                 # all of them, then results/SUMMARY.md
python experiments/watchdog_recovery.py       # one
```
What each one proves is in [`experiments/README.md`](../experiments/README.md).

---

## 3. Tests that are proven to catch their bug

A passing test only matters if it fails when the code is wrong. For the
safety-critical behaviour, the fix was **deliberately removed or reverted**
and the tests were run again; they must fail. All of these did, and the
code was then restored.

| Behaviour | Bug put back | Tests that failed |
|---|---|---|
| SSRF guard | IP pinning removed; redirects followed; private-address rule weakened | `test_outbound.py` |
| Backpressure | The whole cycle skipped again, not only new work | `test_backpressure.py` |
| Lease fencing | A stale worker's result accepted | `test_lease_fencing.py` |
| bcrypt off the event loop | Hashing back on the event loop | `test_auth_hashing.py` (0.5 s loop stall) |
| Equal-time login | No dummy hash for unknown users | `test_auth_hashing.py` |
| DLQ list behind nginx | Route answers only `/admin/dlq/` | `test_admin_dlq_extended.py` |
| DLQ page error state | Error shown as "empty" | `DLQ.test.jsx` |
| Timeline / dashboard | Timeline not rendered; worker-metrics proxy and failure states | `ExecutionTable.test.jsx`, `Dashboard.test.jsx`, `test_worker_metrics_proxy.py` |
| Event labels | An event type without a UI label | `test_event_labels.py` |
| Worker DB backoff | Backoff not started / pre-claim wait removed | `test_worker_db_backoff.py` (2 failed) |
| Retention | "Keep each job's latest run" removed (3 failed); "keep DLQ-referenced runs" removed (1); failure isolation removed (1) | `test_retention.py` |
| Redis down: reads fail open | Fail-open removed (1 failed); fail-open for everything (2 failed: writes and login must stay closed) | `test_rate_limit_headers.py` |
| Durable idempotency | Postgres lookup removed | `test_idempotency_durable.py` (3 failed) |
| Token revocation | Version check removed | `test_token_revocation.py` (3 HTTP tests failed; the WebSocket test **hung**, see §4) |
| Client IP behind proxies | Old second-to-last rule (4 failed); audit log using the TCP peer (1) | `test_client_ip.py`, `test_rate_limit_headers.py`, `test_token_revocation.py` |
| Canary status | Injection not recorded; `/health` constant "healthy"; old "pending forever" rule (3 failed) | `test_canary_status.py`, `test_canary.py` |

Mutation checks are run by hand for each fix (copy the file, break it, run the
tests, restore). No mutation-testing tool is wired into CI. That would be
the next step if the suite needed a systematic score.

---

## 4. Lessons, and tips for this test environment

**Things that tests at one level could not catch:**
- **State that lives in one process.**
  - The canary's health flag was set by the worker process and read by the API process. Unit tests run both in one process, so they passed while production could never report a failure.
  - The first fix also passed its unit tests. It stayed `pending` forever in a real stack, because a new canary is injected every interval. Only the live check, with a worker actually stopped, showed it.
  - **Rule:** anything shared between processes is tested through Redis or Postgres, and checked live.
- **The proxy in front.** The login rate limit keyed every request by nginx's address, and the DLQ redirect dropped the port. Both were invisible to tests that call the API directly. The smoke test and the live checks go through nginx.
- **A test copy of the code.** The dashboard's metric parser tests once tested a copy of the parser, not the real one, so a real bug passed. Tests import the real code.

**Backend tips:**
- **TestClient + SQLite:** TestClient runs the app in another thread, so in-memory SQLite needs `poolclass=StaticPool` and `check_same_thread=False`. `tests/async_test_helpers.SyncToAsyncSessionWrapper` lets async endpoints use a sync session.
- **Module-level mocks:** some files (e.g. `test_rate_limit_headers.py`) stub `db.session` / `queues.redis_client` in `sys.modules` before importing the app. They use `setdefault`, so whichever file imports first wins. Prefer fixtures and `monkeypatch` in new tests.
- **Prometheus metrics are process-global:** assert the *change* in a counter (read before, act, read after), never an absolute value.
- **`FakeRedis` (`tests/conftest.py`) implements only the commands the code uses.** Add a command there (with real Redis semantics) when new code needs one; integration tests cover the real thing.
- **Time:** pass `now` into time-dependent logic (retention cut-offs, canary status) instead of sleeping.
- **A mutation can hang, not fail.** With the revocation check removed, the "revoked token is rejected" WebSocket test connected and waited forever. Wrap mutation runs in `timeout`.
- **Quick runs:** `--no-cov -q -p no:cacheprovider` for one file. Run the full suite with integration before calling anything done.

**Frontend tips:**
- **On Windows, run Vitest from PowerShell with a `C:\` path.** From Git Bash, the `/c/...` path style breaks module resolution and every suite fails.
- **On a laptop, use `--maxWorkers=2`** (`npx vitest run --maxWorkers=2`). It keeps the jsdom suites stable; this is how every frontend result in RESULTS.md was produced.
- **Mock API modules completely.** A test that mocks `../../api/auth` must include every export the component uses (e.g. `logoutEverywhere`), or the component throws at call time.

---

## 5. Continuous integration

`.github/workflows/ci.yml`, on every push to `main` and every pull request into it:

| Job | Checks |
|---|---|
| Backend Lint | `ruff check app/` (same Ruff pin as `requirements.txt`) |
| Backend Tests (Unit) | `pytest -m "not integration"` with the pinned dependencies |
| Integration Tests | `pytest -m integration` against Postgres 16 + Redis 7 service containers |
| Migrations | One head; upgrade empty DB; `alembic check` (no drift); downgrade −1 and re-upgrade; full round trip |
| Frontend Lint | `npm ci && npm run lint` |
| Frontend Build | `npm ci && npm run build` |
| Docker Build | Backend and frontend images build |
| Smoke Test | `docker compose up` with random secrets, wait for health, run `scripts/smoke_test.py --register` (API on :8000, plus the frontend's nginx on :3000 for the DLQ and dashboard steps), logs on failure, tear down |
| Security Scan (Python) | `bandit -r app/` |
| Security Scan (npm) | `npm audit --audit-level=high` |

All dependencies are pinned exactly, so CI, Docker and local runs test the
same versions. A failure in CI caused by a version difference (it happened
once with `croniter`) is the reason for that rule
([DECISIONS.md](DECISIONS.md) #19).

**Not in CI** (needs more time or Docker-in-Docker): the live experiments and
the load tests. They are run before publishing results, and their JSON
output is committed under `experiments/results/`.
