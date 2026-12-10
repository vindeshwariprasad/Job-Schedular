"""Delay queue: a retry's backoff waits in Redis, not in a sleeping worker thread.

Worker with ONE thread. Job A fails once and must retry in 40s
(BASE_RETRY_DELAY=20, attempt 2 -> 20 x 2^1). During that wait:
  * job B must still run immediately (the single thread is free), and
  * orphan recovery (every 30s, VISIBILITY_TIMEOUT=5) must NOT run A again.
After the wait the scheduler promotes A on time and it succeeds.
"""

import json
import threading
import time

from lab import Infra, Lab, Report, TargetServer, no_tracebacks, wait_for

report = Report("delay_queue", "retry backoff never blocks a worker thread, and the retry runs once, on time")
report.settings = {"MAX_WORKERS": 1, "BASE_RETRY_DELAY": 20, "expected_backoff_s": 40, "VISIBILITY_TIMEOUT": 5}


def behaviour(path: str, n: int) -> tuple[int, float]:
    return (500 if path.strip("/") == "a" and n == 1 else 200), 0  # A fails on its first call only


with Infra("delay") as db, TargetServer(behaviour) as target, \
        Lab(db, "delay_queue", MAX_WORKERS=1, BASE_RETRY_DELAY=20, VISIBILITY_TIMEOUT=5) as lab:
    lab.worker()
    lab.scheduler()
    time.sleep(4)
    uid = db.user()
    a = db.enqueue(db.job(uid, {"url": target.url("a"), "method": "GET"}, name="a"))
    wait_for(lambda: db.status(a)[:2] == ("PENDING", 2), 30)
    failed_at = time.time()
    report.check("A failed once and is waiting (PENDING, attempt 2)", db.status(a)[:2] == ("PENDING", 2),
                 str(db.status(a)[:2]))
    a_ready = [m for m in db.redis.lrange("queue:ready:medium", 0, -1) if a in m]
    report.check("A waits in the delayed sorted set, not in a ready queue",
                 db.redis.zcard("queue:delayed:medium") == 1 and not a_ready)
    meta = json.loads(db.one("SELECT metadata_json FROM execution_events WHERE execution_id=%s "
                             "AND event_type='RETRYING'", (a,)))
    report.check("RETRYING event records the 40s backoff", meta.get("retry_in_seconds") == 40, str(meta))

    promoted = {}

    def watch():
        while db.redis.zcard("queue:delayed:medium") > 0 and time.time() - failed_at < 70:
            time.sleep(0.05)
        promoted["t"] = time.time()

    threading.Thread(target=watch, daemon=True).start()

    b = db.enqueue(db.job(uid, {"url": target.url("b"), "method": "GET"}, name="b"))
    b_done = wait_for(lambda: db.status(b)[0] == "SUCCESS", 15)
    b_after = time.time() - failed_at
    report.check("B ran on the single worker thread during A's backoff", b_done, f"{b_after:.1f}s after A failed")

    time.sleep(max(0, failed_at + 34 - time.time()))  # past an orphan-recovery pass (every 30s)
    report.check("orphan recovery did NOT run A again during its backoff",
                 target.hits.get("a") == 1 and db.status(a)[0] == "PENDING", f"hits={target.hits.get('a')}")

    done = wait_for(lambda: db.status(a)[0] == "SUCCESS", 40)
    promo = promoted.get("t", 0) - failed_at
    calls = target.times.get("a", [])
    gap = calls[1] - calls[0] if len(calls) == 2 else None
    report.check("A retried after its backoff and succeeded", done and db.status(a)[:2] == ("SUCCESS", 2),
                 str(db.status(a)[:2]))
    report.check("scheduler promoted A on time (40s, within 1.5s)", 39 <= promo <= 41.5, f"{promo:.1f}s")
    report.check("A's target called exactly twice (no duplicate run)", target.hits.get("a") == 2,
                 str(target.hits.get("a")))
    report.check("delayed set empty afterwards", db.redis.zcard("queue:delayed:medium") == 0)
    report.number("other_job_ran_during_backoff_after", round(b_after, 1), "s", "single worker thread stayed free")
    report.number("retry_promoted_after", round(promo, 1), "s", "configured backoff 40s")
    report.number("retry_call_gap", round(gap, 1) if gap else None, "s",
                  "backoff + worker idle pickup (up to WORKER_POLL_TIMEOUT=5s)")
    no_tracebacks(report, lab)

report.exit()
