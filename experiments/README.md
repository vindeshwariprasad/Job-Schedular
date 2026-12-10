# Experiments

Reproducible scenarios behind every number in [`docs/RESULTS.md`](../docs/RESULTS.md).

Each experiment starts **real processes** from this repo (API, scheduler,
worker) against a **fresh, isolated environment**:
- new Postgres 16 + Redis 7 containers with a random password and random free ports, migrated to the current schema, and removed afterwards;
- or, for the load test, the Docker Compose stack in a production-like setup (gunicorn).

It then breaks things on purpose (kills workers, pauses Redis, overloads the
queue, sends malicious URLs) and checks what happens.

Every run writes `results/<experiment>.json` with:
- the PASS/FAIL checks and the measured numbers;
- the settings used;
- the git commit and the machine it ran on.

No secrets are stored: passwords and JWT keys are generated per run.

## Prerequisites
- Docker (Docker Desktop on Windows/macOS)
- Python 3.13 with the project dependencies installed:
  `pip install -r requirements.txt -c constraints.txt`

## Run
```bash
python experiments/run_all.py                 # everything, one after another (~10 min)
python experiments/run_all.py heartbeat authz # only some
python experiments/watchdog_recovery.py --profile default --trials 3
python experiments/load_test.py --users 50 --duration 60
```
`run_all.py` also writes `results/SUMMARY.md`. Experiments run **sequentially**
on purpose: timing numbers would be skewed if two competed for the CPU.

## Scenarios

| Script | What it proves | How |
|---|---|---|
| `heartbeat.py` | A long job keeps heartbeating, so it is never mistaken for dead | Worker with a 1s heartbeat runs an 8s job; samples `heartbeat_at` |
| `watchdog_recovery.py` | A crashed worker's job is recovered and finished; a healthy long job runs **once** | Hard-kills the worker mid-job (3 trials); a job longer than `VISIBILITY_TIMEOUT` must not be re-run. `--profile fast` (1s/4s/1s) or `default` (10s/30s/15s, the shipped settings) |
| `lease_fencing.py` | A worker presumed dead can't overwrite the newer run's result | Scheduler judges a 2s timeout while the worker beats every 10s; the first run's late SUCCESS must be discarded |
| `delay_queue.py` | Retry backoff never blocks a worker thread; the retry runs once, on time | 1-thread worker; job A waits a 40s backoff while job B runs; orphan recovery must not re-run A |
| `leader_election.py` | Never two leaders; fast resume after a Redis blip; standby takes over | Two schedulers; Redis paused 10s; leader hard-killed; leader gauge sampled every 0.25s |
| `backpressure.py` | Overload holds back new work but recovery keeps running | Queue filled past CRITICAL; a dead worker's job must still be recovered; a due schedule must wait |
| `postgres_restart.py` | A database restart loses no jobs | Restarts Postgres while jobs are queued (`--runs N`); runs caught mid-flight are recovered by the watchdog. Also measures the worker's error churn while the database is gone |
| `ssrf_guard.py` | Internal addresses are refused at creation and at send time | 12 internal URLs × 2 fields at the API; rows that bypass the API (incl. a hostname resolving to 127.0.0.1) at the worker; an internal webhook. A local "internal service" must receive 0 requests |
| `pagination.py` | Deep pages cost the same as the first page; no duplicates/skips; tampered cursors rejected | 50,000 jobs; first vs ~49,980-deep page; keyset vs OFFSET (`EXPLAIN ANALYZE`, median of 7); 9 kinds of tampered cursor |
| `authz.py` | No cross-user access, roles enforced, forged tokens refused, never a 5xx | User B / VIEWER / bad tokens attack user A's data and admin endpoints |
| `load_test.py` | Latency under load on the production-like stack; DB pools within budget | `loadtest/locustfile.py` (50 users, 60s) against gunicorn (2 workers); pool capacity/timeouts; kills a gunicorn worker |

## Reading the numbers honestly
- **Machine-specific.** Timings describe the machine in each JSON's `machine` block (a laptop running Docker Desktop), not a production server.
- **Fast vs default settings.** `watchdog_recovery --profile fast` shows the mechanism quickly (seconds). Quote `--profile default` for what a real deployment does (about 40s).
- **The load test is closed-loop.** Each virtual user waits 1–2s between requests, so throughput reflects the offered load (≈ users ÷ think time), not the server's maximum capacity.
- **Ratios of tiny times are noisy.** The keyset query takes about 0.1ms, so "N× faster than OFFSET" swings between runs. Quote the absolute times and the rows read (21 vs 49,980).
- **Resolution.** "Resumed in 0.0s" means within one 0.2s poll.
