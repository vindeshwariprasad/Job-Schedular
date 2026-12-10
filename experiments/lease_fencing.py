"""Lease fencing: a worker presumed dead finishes late; its result is discarded.

Simulates a partition / long pause: the scheduler judges heartbeats against a
2s timeout while the worker only beats every 10s, so the watchdog recovers the
job while its first run is still executing (slowly). The recovered second run
succeeds. When the first run finally finishes, its lease token no longer
matches the row, so its stale SUCCESS must be discarded, not recorded.
"""

from lab import Infra, Lab, Report, TargetServer, metric, metrics_at, no_tracebacks, wait_for

FIRST_RUN_SECONDS = 8

report = Report("lease_fencing", "a stale worker's late result is rejected; the newer run's result stands")
report.settings = {"worker": {"HEARTBEAT_INTERVAL": 10, "HEARTBEAT_TIMEOUT": 30},
                   "scheduler": {"HEARTBEAT_INTERVAL": 1, "HEARTBEAT_TIMEOUT": 2, "WATCHDOG_INTERVAL": 1},
                   "first_run_seconds": FIRST_RUN_SECONDS}

with Infra("fence") as db, \
        TargetServer(lambda path, n: (200, FIRST_RUN_SECONDS if n == 1 else 0)) as target, \
        Lab(db, "lease_fencing", VISIBILITY_TIMEOUT=3600) as lab:
    worker, wport = lab.worker(HEARTBEAT_INTERVAL=10, HEARTBEAT_TIMEOUT=30)
    lab.scheduler(HEARTBEAT_INTERVAL=1, HEARTBEAT_TIMEOUT=2, WATCHDOG_INTERVAL=1)
    wait_for(lambda: metrics_at(wport), 30)
    ex = db.enqueue(db.job(db.user(), {"url": target.url("x"), "method": "GET"}))

    wait_for(lambda: target.hits.get("x", 0) >= 2 and "SUCCEEDED" in db.events(ex), 40, 0.3)
    # Let the first (slow) run finish and attempt its late write.
    wait_for(lambda: "Discarding stale success" in worker.logs(), FIRST_RUN_SECONDS + 10, 0.3)

    status, attempt, lease = db.one("SELECT status, attempt, lease_token FROM executions WHERE execution_id=%s",
                                    (ex,))
    ev = db.events(ex)
    stale = metric(metrics_at(wport), "worker_stale_results_total", '{outcome="success"}') or 0
    report.check("watchdog recovered the run while it was still executing", "RECOVERED" in ev, str(ev))
    report.check("target called by both runs", target.hits.get("x") == 2, str(target.hits.get("x")))
    report.check("final state is the recovered run's SUCCESS (attempt 2)", status == "SUCCESS" and attempt == 2,
                 f"{status} attempt={attempt}")
    report.check("exactly one SUCCEEDED event (late result not recorded)", ev.count("SUCCEEDED") == 1, str(ev))
    report.check("worker counted the discarded stale success", stale == 1.0, str(stale))
    report.check("lease retired after success", lease is None)
    report.check("worker logged the discarded result", "Discarding stale success" in worker.logs())
    report.number("stale_results_discarded", int(stale), "result")
    report.number("results_recorded", ev.count("SUCCEEDED"), "result", "only the current lease holder's")
    no_tracebacks(report, lab)

report.exit()
