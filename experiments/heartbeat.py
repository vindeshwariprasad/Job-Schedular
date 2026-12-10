"""Heartbeat: a real worker proves it is alive while a long job runs.

Setup: one worker process (heartbeat every 1s, scaled down from the default
10s so the run is short). The job calls a local server that answers after 8s.

Proves: while the job runs, `heartbeat_at` advances about once per interval,
is written by exactly one worker, and is never older than the timeout, so the
watchdog would never mistake this healthy long job for a dead one.
"""

from lab import Infra, Lab, Report, TargetServer, metric, metrics_at, no_tracebacks, wait_for

JOB_SECONDS, INTERVAL, TIMEOUT = 8, 1, 3

report = Report("heartbeat", "a long-running job keeps heartbeating, so it is never mistaken for dead")
report.settings = {"job_seconds": JOB_SECONDS, "HEARTBEAT_INTERVAL": INTERVAL, "HEARTBEAT_TIMEOUT": TIMEOUT}

with Infra("hb") as db, TargetServer(lambda path, n: (200, JOB_SECONDS)) as target, \
        Lab(db, "heartbeat", HEARTBEAT_INTERVAL=INTERVAL, HEARTBEAT_TIMEOUT=TIMEOUT) as lab:
    worker, port = lab.worker()
    wait_for(lambda: metrics_at(port), 30)
    uid = db.user()
    ex = db.enqueue(db.job(uid, {"url": target.url("slow"), "method": "GET"}))

    beats, ages, owners = [], [], set()
    end_status = None

    def sample():
        global end_status
        status, wid, hb, age = db.one("SELECT status, worker_id, heartbeat_at, "
                                      "extract(epoch FROM now() - heartbeat_at) FROM executions "
                                      "WHERE execution_id=%s", (ex,))
        if status == "RUNNING":
            owners.add(wid)
            if hb and (not beats or hb != beats[-1]):
                beats.append(hb)
            ages.append(float(age))
        end_status = status
        return status in ("SUCCESS", "FAILED")

    wait_for(sample, JOB_SECONDS + 20, 0.25)
    text = metrics_at(port)

    report.check("job ran to SUCCESS", end_status == "SUCCESS", str(end_status))
    report.check("RUNNING row owned by exactly one worker", len(owners) == 1, str(len(owners)))
    report.check(f"heartbeat advanced repeatedly during the {JOB_SECONDS}s job", len(beats) >= JOB_SECONDS - 2,
                 f"{len(beats)} distinct heartbeats")
    report.check(f"heartbeat never older than the {TIMEOUT}s timeout", ages and max(ages) < TIMEOUT,
                 f"max age {max(ages):.2f}s" if ages else "no samples")
    report.check("worker_heartbeat_active back to 0 after the job",
                 metric(text, "worker_heartbeat_active") == 0.0)
    report.check("no heartbeat write failures", metric(text, "worker_heartbeat_failures_total") == 0.0)
    report.check("target called exactly once", target.hits.get("slow") == 1, str(target.hits.get("slow")))
    report.number("heartbeats_during_job", len(beats), "beats", f"{JOB_SECONDS}s job, {INTERVAL}s interval")
    report.number("max_heartbeat_age", round(max(ages), 2) if ages else None, "s", f"timeout is {TIMEOUT}s")
    worker.stop()
    report.check("worker log: heartbeat thread started", "Heartbeat started" in worker.logs())
    no_tracebacks(report, lab)

report.exit()
