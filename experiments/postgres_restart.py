"""Postgres restart: queued jobs survive a database restart and all complete.

A worker and a scheduler run normally. Five executions are queued, then the
Postgres container is restarted (connections refused / dropped meanwhile).

Proves: no job is lost. Jobs whose RUNNING mark was written just before the
connection dropped can't record an outcome; they stay RUNNING with a stopped
heartbeat, and the scheduler's watchdog recovers them (RECOVERED), so every
job ends in SUCCESS. Whether any job gets caught in that window is a race,
so --runs repeats the restart.

Also measures the worker's error churn while the database is gone. Before
the fix this was ~7 errors/s (a failed claim was re-queued and re-claimed at
once); the worker now backs off 1 s -> 30 s on connection errors.

Usage: python experiments/postgres_restart.py [--runs 3]
"""

import argparse
import json
import subprocess  # nosec B404 - runs fixed docker commands for the experiment
import time

import psycopg2
from lab import Infra, Lab, Report, run, wait_for

ap = argparse.ArgumentParser()
ap.add_argument("--runs", type=int, default=3)
args = ap.parse_args()

report = Report("postgres_restart", "a database restart loses no jobs; stuck runs are recovered by the watchdog")
report.settings = {"runs": args.runs, "jobs_per_run": 5, "watchdog": "default settings (10s/30s/15s)"}

totals = {"jobs": 0, "completed": 0, "recovered": 0, "churn_per_s": [], "complete_after_s": []}
with Infra("pgrestart") as db, Lab(db, "postgres_restart") as lab:
    worker, _ = lab.worker()
    lab.scheduler()
    time.sleep(4)
    jid = db.job(db.user(), {"expression": "1+1"}, task_type="math")

    for i in range(args.runs):
        ids = [db.enqueue(jid, push=False) for _ in range(5)]
        restart = subprocess.Popen(["docker", "restart", "-t", "0", db.pg_name])  # nosec B603 B607
        for e in ids:
            db.redis.lpush("queue:ready:medium", json.dumps({"execution_id": e, "job_id": jid, "trace_id": e}))
        errors_before, t0 = worker.logs().count("Worker error"), time.time()
        time.sleep(10)
        churn = (worker.logs().count("Worker error") - errors_before) / (time.time() - t0)
        restart.wait()
        wait_for(lambda: run(["docker", "exec", db.pg_name, "pg_isready", "-U", "postgres"]).returncode == 0, 60, 0.5)
        db.conn = psycopg2.connect(host="127.0.0.1", port=db.pg_port, user="postgres",
                                   password=db.password, dbname=db.db)
        db.conn.autocommit = True  # this script's own connection died with the restart
        back = time.time()
        done = wait_for(lambda ids=ids: all(db.status(e)[0] == "SUCCESS" for e in ids), 120, 0.5)
        took = time.time() - back
        recovered = sum("RECOVERED" in db.events(e) for e in ids)
        report.check(f"run {i + 1}: all 5 jobs completed after the restart", done,
                     f"{took:.1f}s after Postgres was back; {recovered} recovered by the watchdog")
        totals["jobs"] += 5
        totals["completed"] += sum(db.status(e)[0] == "SUCCESS" for e in ids)
        totals["recovered"] += recovered
        totals["churn_per_s"].append(round(churn, 1))
        totals["complete_after_s"].append(round(took, 1))
    report.check("worker and scheduler survived every restart", all(p.alive() for p in lab.procs))
    # Errors ARE expected while the database restarts (they are logged with a
    # stack trace on purpose); anything else would be a real problem.
    db_errors = ("OperationalError", "InterfaceError", "server closed", "database system is", "connection",
                 "Database unreachable")
    unexpected = [ln for ln in lab.all_logs().splitlines()
                  if '"level": "ERROR"' in ln and not any(k in ln for k in db_errors)]
    report.check("the only errors logged were database-connection errors", not unexpected,
                 unexpected[0][:160] if unexpected else "")

report.number("jobs_lost", totals["jobs"] - totals["completed"], "jobs", f"of {totals['jobs']} queued across restarts")
report.number("jobs_recovered_by_watchdog", totals["recovered"], "jobs", "caught RUNNING when the connection dropped")
report.number("all_done_after_restart_s", totals["complete_after_s"], "s", "per run; ~30-45 s when the watchdog had to step in")
report.number("worker_error_churn_per_s", totals["churn_per_s"], "errors/s",
              "while the database was down, over a 10 s window (was ~7/s before the backoff fix)")
report.exit()
