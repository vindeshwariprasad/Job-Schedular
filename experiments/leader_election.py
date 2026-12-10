"""Leader election: two real schedulers, never two leaders at once.

1. Two scheduler processes start; exactly one becomes leader.
2. Redis is paused for 10s: the leader can't prove it holds the lock, so it
   steps down. When Redis returns, leadership resumes quickly (the lock is
   still ours, so the ownership-checked acquire takes it back at once instead
   of waiting out the 30s TTL; the old code took 34s).
3. The leader is hard-killed (no lock release): the standby takes over once
   the lock's TTL (30s) expires.
Throughout, the leader gauge of both processes is sampled every 0.25s and
must never show two leaders.
"""

import threading
import time

from lab import Infra, Lab, Report, metric, metrics_at, no_tracebacks, wait_for

report = Report("leader_election", "never two leaders; fast resume after a Redis blip; standby takes over")
report.settings = {"LEADER_TTL": 30, "STANDBY_RETRY_INTERVAL": 5, "redis_pause_s": 10, "sample_every_s": 0.25}

with Infra("leader") as db, Lab(db, "leader_election") as lab:
    procs = {}
    for name in ("S1", "S2"):
        p, port = lab.scheduler(name)
        procs[name] = (p, port)

    def is_leader(name):
        p, port = procs[name]
        if not p.alive():
            return False
        try:
            return metric(metrics_at(port), "scheduler_is_leader") == 1.0
        except Exception:
            return False

    def leaders():
        return [n for n in procs if is_leader(n)]

    samples, stop = [], threading.Event()

    def sampler():
        while not stop.is_set():
            samples.append(leaders())
            time.sleep(0.25)

    wait_for(lambda: len(leaders()) == 1, 30)
    threading.Thread(target=sampler, daemon=True).start()
    report.check("exactly one leader of two schedulers", len(leaders()) == 1, str(leaders()))

    db.pause_redis()
    time.sleep(10)
    during = leaders()
    db.unpause_redis()
    back = time.monotonic()
    report.check("leader stepped down while Redis was unreachable", during == [], str(during))
    wait_for(lambda: len(leaders()) == 1, 40)
    resumed = time.monotonic() - back
    report.check("leadership resumed quickly after Redis returned (old code: 34s)", len(leaders()) == 1
                 and resumed < 7, f"{resumed:.1f}s")

    victim = leaders()[0]
    other = next(n for n in procs if n != victim)
    procs[victim][0].kill()
    killed = time.monotonic()
    wait_for(lambda: leaders() == [other], 45)
    took = time.monotonic() - killed
    report.check("standby took over after the leader was hard-killed (TTL 30s + retry 5s)",
                 leaders() == [other] and took < 37, f"{took:.1f}s")
    stop.set()
    time.sleep(0.3)
    doubles = [s for s in samples if len(s) > 1]
    report.check(f"never two leaders at once ({len(samples)} samples)", not doubles, str(doubles[:2]))
    no_tracebacks(report, lab)

report.number("leader_samples", len(samples), "samples", "every 0.25s across the whole run")
report.number("double_leader_samples", len(doubles), "samples")
report.number("resume_after_redis_blip", round(resumed, 1), "s",
              "measured with 0.2s polling (0.0 = within one poll); old code: 34s")
report.number("failover_after_leader_crash", round(took, 1), "s", "bounded by the 30s lock TTL")
report.exit()
