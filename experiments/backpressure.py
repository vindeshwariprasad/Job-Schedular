"""Backpressure: overload holds back NEW work only; recovery keeps running.

Thresholds are lowered (WARN=2, CRITICAL=3) and the ready queues are filled
past CRITICAL while no worker runs. Meanwhile:
  * a job whose worker died (RUNNING, last heartbeat 5 minutes ago) must still
    be recovered by the watchdog, and
  * a cron schedule that is due must NOT create a new execution.
Then a worker starts, drains the queue, the recovered job succeeds, and the
held schedule runs.
"""

import time

from lab import Infra, Lab, Report, metric, metrics_at, no_tracebacks, wait_for

report = Report("backpressure", "under CRITICAL overload, new work is held but the watchdog still recovers jobs")
report.settings = {"BACKPRESSURE_WARN_THRESHOLD": 2, "BACKPRESSURE_CRITICAL_THRESHOLD": 3, "backlog_items": 10}

with Infra("bp") as db, Lab(db, "backpressure", BACKPRESSURE_WARN_THRESHOLD=2,
                            BACKPRESSURE_CRITICAL_THRESHOLD=3) as lab:
    uid = db.user()
    stuck_job = db.job(uid, {"expression": "2+3"}, task_type="math", name="stuck")
    stuck = "stuck-" + str(stuck_job)
    db.sql("INSERT INTO executions (job_id, execution_id, trace_id, status, attempt, started_at, worker_id, "
           "heartbeat_at, lease_token) VALUES (%s, %s, %s, 'RUNNING', 1, now() - interval '5 min', "
           "'dead-host:1:dead', now() - interval '5 min', 'old-lease')", (stuck_job, stuck, stuck))
    due_job = db.job(uid, {"expression": "1+1"}, task_type="math", name="due")
    db.sql("INSERT INTO schedules (job_id, cron_expression, next_run_at, status, run_count) "
           "VALUES (%s, '* * * * *', now() - interval '1 min', 'active', 0)", (due_job,))
    for i in range(10):  # backlog: canary messages the worker will later drain
        db.redis.lpush("queue:ready:low", f'{{"type": "canary", "canary_id": "backlog-{i}", "injected_at": 0}}')
    depth = sum(db.redis.llen(q) for q in ("queue:ready:high", "queue:ready:medium", "queue:ready:low"))
    report.check("queue filled past CRITICAL before the scheduler starts", depth > 3, f"depth={depth}")

    sched, sport = lab.scheduler()
    started = time.monotonic()
    recovered = wait_for(lambda: "RECOVERED" in db.events(stuck), 60)
    rec_s = time.monotonic() - started
    report.check("watchdog recovered the dead worker's job DURING critical backpressure", recovered,
                 f"{rec_s:.1f}s after scheduler start")
    time.sleep(5)
    held = db.one("SELECT count(*) FROM executions WHERE job_id=%s", (due_job,))
    report.check("due schedule held back: no new execution while overloaded", held == 0, f"executions={held}")
    report.check("scheduler logged CRITICAL backpressure", "Backpressure CRITICAL" in sched.logs())
    throttled = metric(metrics_at(sport), "scheduler_cycles_throttled_total") or 0
    report.check("throttled cycles counted (scheduler_cycles_throttled_total > 0)", throttled > 0, str(throttled))

    lab.worker()
    drained = wait_for(lambda: db.status(stuck)[0] == "SUCCESS", 60)
    report.check("after the queue drained: recovered job ran to SUCCESS", drained, str(db.status(stuck)[0]))
    ran = wait_for(lambda: db.one("SELECT count(*) FROM executions WHERE job_id=%s AND status='SUCCESS'",
                                  (due_job,)) > 0, 90)
    report.check("held schedule ran once the queue drained", ran)
    result = db.one("SELECT result FROM executions WHERE execution_id=%s", (stuck,))
    report.check("recovered job stored its result (2+3 = 5)", isinstance(result, dict) and result.get("result") == 5,
                 str(result))
    no_tracebacks(report, lab)

report.number("recovery_under_critical_backpressure", round(rec_s, 1), "s", "after scheduler start, queue > CRITICAL")
report.number("new_executions_while_overloaded", held, "executions")
report.number("throttled_cycles", int(throttled), "cycles")
report.exit()
