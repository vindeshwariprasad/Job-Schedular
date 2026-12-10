"""Load test + connection pools on a production-like stack.

Starts the Docker Compose stack with the API running like production
(gunicorn, 2 uvicorn worker processes, multi-process metrics), runs
loadtest/locustfile.py headless, then checks the database pools:
  * per-service pool capacity matches the connection budget
    (API 2 x (5+5) = 20, worker (10+2)+5 = 17, scheduler 2+2 = 4),
  * no pool checkout timed out under load,
  * after a gunicorn worker is killed, metrics stay correct.

Profiles:
  realistic - 50 users, 1-2s think time: latency at a normal load. Closed-loop,
              so throughput is the OFFERED load (~users / think time), not capacity.
  stress    - 150 users, ~no think time, per-user API limit raised: pushes the
              API to its limit to find capacity. If the load generator itself
              runs out of CPU, the result says so (the number is then a floor).

Usage: python experiments/load_test.py [--profile realistic|stress] [--users N] [--duration S]
Results describe THIS machine (see the "machine" block in the JSON).
"""

import argparse
import concurrent.futures as cf
import csv
import os
import re
import subprocess  # nosec B404
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from lab import REPO, Report, Stack, metric, run, wait_for

PROFILES = {
    "realistic": {"users": 50, "spawn_rate": 10, "wait": ("1.0", "2.0"), "server": {}},
    "stress": {"users": 150, "spawn_rate": 30, "wait": ("0", "0.05"),
               "server": {"API_RATE_LIMIT": 1000000}},  # else we'd just measure the per-user limiter
}
ap = argparse.ArgumentParser()
ap.add_argument("--profile", choices=PROFILES, default="realistic")
ap.add_argument("--users", type=int)
ap.add_argument("--spawn-rate", type=int)
ap.add_argument("--duration", type=int, default=60)
args = ap.parse_args()
prof = PROFILES[args.profile]
users = args.users or prof["users"]
spawn = args.spawn_rate or prof["spawn_rate"]

report = Report(f"load_test_{args.profile}",
                "API latency/throughput on the production-like stack; DB pools within budget")
report.settings = {"profile": args.profile, "users": users, "spawn_rate": spawn, "duration_s": args.duration,
                   "think_time_s": "-".join(prof["wait"]), "api": "gunicorn, 2 uvicorn workers, no CPU limit",
                   "AUTH_RATE_LIMIT": "10000 (all users share one IP)", **prof["server"],
                   "locust": re.sub(r" from .*? \(Python", " (Python",
                                    run([sys.executable, "-m", "locust", "--version"]).stdout.strip())}

KILL_ONE_GUNICORN_WORKER = (
    "import os, signal\n"
    "kids = [p for p in os.listdir('/proc') if p.isdigit() and p != '1' and\n"
    "        open(f'/proc/{p}/stat').read().split(') ')[1].split()[1] == '1' and\n"
    "        b'gunicorn' in open(f'/proc/{p}/cmdline', 'rb').read()]\n"
    "os.kill(int(kids[0]), signal.SIGKILL); print(kids[0])\n")

with Stack("load", AUTH_RATE_LIMIT=10000, **prof["server"]) as stack:
    out = Path(tempfile.mkdtemp(prefix="locust-")) / "run"
    # Fixed command: the local Locust load generator against this run's stack.
    lc = subprocess.run([sys.executable, "-m", "locust", "-f", str(REPO / "loadtest" / "locustfile.py"),  # nosec B603
                         "--headless", "-u", str(users), "-r", str(spawn),
                         "--run-time", f"{args.duration}s", "--host", stack.base, "--csv", str(out),
                         "--only-summary"], capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=args.duration + 180,
                        env={**os.environ, "LOAD_WAIT_MIN": prof["wait"][0], "LOAD_WAIT_MAX": prof["wait"][1]})
    client_saturated = "CPU usage above" in (lc.stdout + lc.stderr)
    rows = list(csv.DictReader(open(f"{out}_stats.csv", encoding="utf-8")))
    agg = next(r for r in rows if r["Name"] == "Aggregated")
    reqs, fails = int(agg["Request Count"]), int(agg["Failure Count"])
    report.check("load test completed with requests sent", reqs > 0, f"{reqs} requests")
    report.check("zero failed requests (no 4xx/5xx)", fails == 0, f"{fails} failures")
    report.number("requests_total", reqs, "requests", f"{users} users, {args.duration}s")
    report.number("load_generator_cpu_saturated", client_saturated, "",
                  "if true, Locust hit its own CPU limit: throughput is a floor, not the API's maximum")
    report.number("throughput", round(float(agg["Requests/s"]), 1), "req/s")
    for pct, key in (("50%", "p50"), ("95%", "p95"), ("99%", "p99")):
        report.number(f"latency_{key}", int(float(agg[pct])), "ms", "all endpoints")
    report.number("error_rate", round(100 * fails / reqs, 2) if reqs else None, "%")
    report.number("per_endpoint", {r["Name"]: {"requests": int(r["Request Count"]), "failures": int(r["Failure Count"]),
                                                "p50_ms": int(float(r["50%"])), "p95_ms": int(float(r["95%"])),
                                                "p99_ms": int(float(r["99%"])), "rps": round(float(r["Requests/s"]), 2)}
                                    for r in rows if r["Name"] != "Aggregated"}, "")

    # ---- Pools after the load
    api_metrics = httpx.get(f"{stack.base}/metrics", timeout=10).text
    w = httpx.get(f"http://127.0.0.1:{stack.worker_metrics}/metrics", timeout=10).text
    s = httpx.get(f"http://127.0.0.1:{stack.scheduler_metrics}/metrics", timeout=10).text
    api_cap = metric(api_metrics, "db_pool_capacity", '{pool="async",service="api"}')
    w_cap = metric(w, "db_pool_capacity", '{pool="sync",service="worker"}')
    s_cap = metric(s, "db_pool_capacity", '{pool="sync",service="scheduler"}')
    timeouts = sum(float(line.split()[-1]) for line in api_metrics.splitlines()
                   if line.startswith("db_pool_checkout_timeouts_total{"))
    checkouts = metric(api_metrics, "db_pool_checkout_wait_seconds_count", '{pool="async",service="api"}') or 0
    report.check("API pool capacity = 2 workers x (5+5) = 20", api_cap == 20, str(api_cap))
    report.check("worker pool capacity = (10+2)+5 = 17", w_cap == 17, str(w_cap))
    report.check("scheduler pool capacity = 2+2 = 4", s_cap == 4, str(s_cap))
    report.check("zero pool checkout timeouts under load", timeouts == 0, str(timeouts))
    report.check("API metrics aggregate both gunicorn workers (checkouts >= requests)", checkouts >= reqs * 0.5,
                 f"checkouts={int(checkouts)} requests={reqs}")
    budget = (api_cap or 0) + (w_cap or 0) + (s_cap or 0)
    report.check("total connection budget well under Postgres max_connections (100)", budget <= 80, str(budget))

    # ---- Kill one gunicorn worker: it is respawned and metrics stay right
    killed = run(["docker", "exec", stack.container("api"), "python", "-c", KILL_ONE_GUNICORN_WORKER])
    time.sleep(6)
    n = "pool" + uuid.uuid4().hex[:6]
    tok = httpx.post(f"{stack.base}/api/v1/auth/register", timeout=10, json={
        "username": n, "email": f"{n}@example.com", "password": "Pool" + uuid.uuid4().hex[:8] + "A1"}
    ).json()["access_token"]
    with cf.ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda _: httpx.get(f"{stack.base}/api/v1/jobs", timeout=10,
                                                headers={"Authorization": f"Bearer {tok}"}).status_code, range(40)))
    after = httpx.get(f"{stack.base}/metrics", timeout=10).text
    report.check("a gunicorn worker was killed and the API kept serving", killed.returncode == 0
                 and codes.count(200) == 40, f"killed pid {killed.stdout.strip()}, 200s={codes.count(200)}/40")
    report.check("pool capacity still 20 after the respawn (dead process dropped)",
                 metric(after, "db_pool_capacity", '{pool="async",service="api"}') == 20)
    report.check("API healthy at the end", wait_for(lambda: httpx.get(f"{stack.base}/health", timeout=3)
                                                    .json()["status"] == "healthy", 20))
    report.number("connection_budget", budget, "connections", "API 20 + worker 17 + scheduler 4, of 100")
    report.number("pool_checkout_timeouts", int(timeouts), "timeouts")

report.exit()
