"""Watchdog: a crashed worker's job is recovered and run to completion; a
healthy long job is NOT run twice.

Real worker and scheduler processes.

Part A - long job runs once: the job takes longer than VISIBILITY_TIMEOUT.
  The OLD rule ("RUNNING longer than VISIBILITY_TIMEOUT -> re-queue") ran such
  jobs twice. Now heartbeats keep it alive: it must run exactly once.
Part B - crash recovery (repeated --trials times): the worker is hard-killed
  mid-job (no graceful shutdown, heartbeats just stop). The watchdog on the
  scheduler must mark it RECOVERED and a new worker must finish it.
  Measures kill -> RECOVERED time.

Profiles:
  fast    - HEARTBEAT_INTERVAL=1, HEARTBEAT_TIMEOUT=4, WATCHDOG_INTERVAL=1,
            VISIBILITY_TIMEOUT=5, 15s job   (quick demo of the mechanism)
  default - the shipped defaults: 10s / 30s / 15s, VISIBILITY_TIMEOUT=30,
            45s job   (the number to quote for a real deployment)

Usage: python watchdog_recovery.py [--profile fast|default] [--trials N]
"""

import argparse
import statistics
import time

from lab import Infra, Lab, Report, TargetServer, no_tracebacks, wait_for

PROFILES = {
    "fast": {"HEARTBEAT_INTERVAL": 1, "HEARTBEAT_TIMEOUT": 4, "WATCHDOG_INTERVAL": 1, "VISIBILITY_TIMEOUT": 5,
             "long_job": 15},
    "default": {"HEARTBEAT_INTERVAL": 10, "HEARTBEAT_TIMEOUT": 30, "WATCHDOG_INTERVAL": 15,
                "VISIBILITY_TIMEOUT": 30, "long_job": 45},
}

ap = argparse.ArgumentParser()
ap.add_argument("--profile", choices=PROFILES, default="fast")
ap.add_argument("--trials", type=int, default=3)
args = ap.parse_args()
cfg = dict(PROFILES[args.profile])
long_job = cfg.pop("long_job")
upper = cfg["HEARTBEAT_TIMEOUT"] + cfg["WATCHDOG_INTERVAL"] + 2  # worst case + margin

report = Report(f"watchdog_recovery_{args.profile}",
                "crashed worker's job is recovered and finished; a healthy long job runs exactly once")
report.settings = {**cfg, "long_job_seconds": long_job, "trials": args.trials}


def behaviour(path: str, n: int) -> tuple[int, float]:
    tag = path.strip("/").split("/")[0]
    if tag == "long":
        return 200, long_job
    return 200, (300 if n == 1 else 0)  # crash jobs: first run hangs (gets killed), rerun is instant


with Infra(f"wd{args.profile[0]}") as db, TargetServer(behaviour) as target, \
        Lab(db, report.name, **cfg) as lab:
    lab.scheduler()
    worker, _ = lab.worker("worker-0")
    uid = db.user()
    time.sleep(3)

    # ---- Part A: long healthy job runs exactly once
    # The job's own HTTP timeout (payload "timeout", default 30s) must exceed its
    # duration, or the call itself times out and is retried (correct, but a different test).
    a = db.enqueue(db.job(uid, {"url": target.url("long"), "method": "GET", "timeout": long_job + 30},
                          name="long"))
    done = wait_for(lambda: db.status(a)[0] in ("SUCCESS", "FAILED"), long_job + 40, 0.5)
    ev = db.events(a)
    report.check(f"A: {long_job}s job (> VISIBILITY_TIMEOUT {cfg['VISIBILITY_TIMEOUT']}s) finished SUCCESS",
                 done and db.status(a)[0] == "SUCCESS", str(db.status(a)[0]))
    report.check("A: ran exactly once (1 STARTED, no RECOVERED, attempt 1, target hit once)",
                 ev.count("STARTED") == 1 and "RECOVERED" not in ev and db.status(a)[1] == 1
                 and target.hits.get("long") == 1, f"events={ev} hits={target.hits.get('long')}")

    # ---- Part B: crash recovery trials
    took_all = []
    for i in range(args.trials):
        tag = f"crash{i}"
        ex = db.enqueue(db.job(uid, {"url": target.url(tag), "method": "GET"}, name=tag))
        wait_for(lambda tag=tag: target.hits.get(tag) == 1, 30)  # first run's HTTP call is in flight
        first_owner = db.status(ex)[2]
        worker.kill()
        killed = time.monotonic()
        recovered = wait_for(lambda ex=ex: "RECOVERED" in db.events(ex), upper + 10, 0.2)
        took = time.monotonic() - killed
        took_all.append(round(took, 1))
        report.check(f"B{i + 1}: recovered after the kill (<= timeout + watchdog interval + 2s = {upper}s)",
                     recovered and took <= upper, f"{took:.1f}s")
        worker, _ = lab.worker(f"worker-{i + 1}")
        finished = wait_for(lambda ex=ex: db.status(ex)[0] == "SUCCESS", 60, 0.3)
        status, attempt, owner = db.status(ex)
        report.check(f"B{i + 1}: a new worker finished it (SUCCESS, attempt 2, different worker)",
                     finished and attempt == 2 and owner and owner != first_owner, f"{status} attempt={attempt}")
        report.check(f"B{i + 1}: timeline STARTED -> RECOVERED -> STARTED -> SUCCEEDED",
                     db.events(ex) == ["STARTED", "RECOVERED", "STARTED", "SUCCEEDED"], str(db.events(ex)))
    report.check("processing list empty at the end (dead workers' claims removed)",
                 db.redis.llen("queue:processing") == 0, str(db.redis.llen("queue:processing")))
    report.check("watchdog logged the recoveries", "Recovered execution from a dead worker" in lab.all_logs())
    no_tracebacks(report, lab)

report.number("long_job_runs", target.hits.get("long", 0), "runs",
              f"{long_job}s job vs VISIBILITY_TIMEOUT {cfg['VISIBILITY_TIMEOUT']}s (old rule re-queued at that point)")
report.number("recovery_seconds_each_trial", took_all, "s", "hard kill -> RECOVERED")
if took_all:
    report.number("recovery_seconds_median", statistics.median(took_all), "s")
    report.number("recovery_seconds_max", max(took_all), "s", f"theoretical worst case ~{upper - 2}s")
report.exit()
