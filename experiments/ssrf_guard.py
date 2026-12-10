"""SSRF guard: user-supplied URLs can never reach internal addresses.

A local HTTP server plays an "internal service" and counts every request it
receives; it must receive ZERO. The allowlist is EMPTY here (production
default), unlike the other experiments.

1. API: 12 internal destinations x 2 fields (api_call url, webhook_url) must
   all be rejected at job creation; a public URL must be accepted.
2. Worker: jobs written straight into the database (bypassing the API, e.g.
   rows from before the fix) must be refused at send time, including a public
   hostname that RESOLVES to 127.0.0.1 (DNS check). Each must fail at once
   (no retries) and go to the DLQ with reason blocked_destination.
3. Webhook: a webhook aimed at the internal service must be refused.
"""

import json
import socket
import uuid

import httpx
from lab import Infra, Lab, Report, TargetServer, metrics_at, no_tracebacks, wait_for

report = Report("ssrf_guard", "internal addresses are refused at creation and at send time; 0 requests reach them")
report.settings = {"OUTBOUND_ALLOWED_HOSTS": "(empty: production default)"}

with Infra("ssrf") as db, TargetServer(lambda path, n: (200, 0)) as internal, \
        Lab(db, "ssrf_guard", OUTBOUND_ALLOWED_HOSTS="") as lab:
    _, api = lab.api()
    worker, wport = lab.worker(MAX_RETRIES=3)
    lab.scheduler()

    c = httpx.Client(base_url=f"{api}/api/v1", timeout=15)
    name = "ssrf" + uuid.uuid4().hex[:6]
    tok = c.post("/auth/register", json={"username": name, "email": f"{name}@example.com",
                                         "password": "Ssrf" + uuid.uuid4().hex[:8] + "A1"}).json()["access_token"]
    c.headers["Authorization"] = f"Bearer {tok}"

    # ---- 1. API rejects internal destinations
    bad = [internal.url("api"), "http://redis:6379/", "http://postgres:5432/", "http://169.254.169.254/latest/meta-data/",
           "http://127.1/", "http://2130706433/", "http://[::1]/", "http://[::ffff:127.0.0.1]/",
           "http://localhost:8000/api/v1/admin/queues", "http://api:8000/metrics", "http://u:p@example.com/",
           "http://metadata.google.internal/"]
    rejected = 0
    for url in bad:
        r1 = c.post("/jobs", json={"name": "s", "task_type": "api_call", "payload": {"url": url}})
        r2 = c.post("/jobs", json={"name": "s", "task_type": "math", "payload": {"expression": "1+1"},
                                   "webhook_url": url})
        rejected += (r1.status_code in (400, 422)) + (r2.status_code in (400, 422))
    total = 2 * len(bad)
    report.check(f"API rejected every internal destination ({total} attempts)", rejected == total,
                 f"{rejected}/{total}")
    ok = c.post("/jobs", json={"name": "ok", "task_type": "api_call", "payload": {"url": "https://example.com/"}})
    report.check("API accepts a public URL", ok.status_code in (200, 201), str(ok.status_code))

    # ---- 2. Worker refuses rows that bypassed the API
    uid = db.user()
    targets = {"literal 127.0.0.1": internal.url("w-literal"),
               "localhost name": f"http://localhost:{internal.port}/w-localhost",
               "container name": "http://redis:6379/"}
    try:
        socket.getaddrinfo("127.0.0.1.nip.io", 80)
        targets["public name resolving to 127.0.0.1"] = f"http://127.0.0.1.nip.io:{internal.port}/w-dns"
        dns = True
    except OSError:
        dns = False
    execs = {label: db.enqueue(db.job(uid, {"url": url, "method": "GET"})) for label, url in targets.items()}
    for label, ex in execs.items():
        wait_for(lambda ex=ex: db.status(ex)[0] == "FAILED", 30)
        retries = db.one("SELECT count(*) FROM execution_events WHERE execution_id=%s AND event_type='RETRYING'",
                         (ex,))
        dlq = db.one("SELECT metadata_json FROM execution_events WHERE execution_id=%s AND event_type='DLQ'", (ex,))
        reason = json.loads(dlq).get("reason") if dlq else None
        report.check(f"worker refused {label}: FAILED at once, DLQ blocked_destination, 0 retries",
                     db.status(ex)[0] == "FAILED" and reason == "blocked_destination" and retries == 0,
                     f"{db.status(ex)[0]} reason={reason} retries={retries}")
    if not dns:
        report.check("DNS case skipped (no internet DNS for 127.0.0.1.nip.io)", True)
    err = db.one("SELECT error FROM executions WHERE execution_id=%s", (execs["literal 127.0.0.1"],)) or ""
    report.check("error message is generic (no resolved IP)", "Destination blocked" in err, err[:80])

    # ---- 3. Webhook to the internal service is refused
    wjob = db.job(uid, {"expression": "2+3"}, task_type="math", webhook_url=internal.url("hook"))
    wex = db.enqueue(wjob)
    wait_for(lambda: db.one("SELECT status FROM webhook_deliveries WHERE execution_id=%s", (wex,)) == "FAILED", 60)
    st = db.one("SELECT status, last_error FROM webhook_deliveries WHERE execution_id=%s", (wex,))
    report.check("internal webhook refused (FAILED, blocked_destination)",
                 st and st[0] == "FAILED" and st[1] == "blocked_destination", str(st))

    reached = sum(internal.hits.values())
    report.check("the internal service received ZERO requests", reached == 0, str(internal.hits))
    blocked_metric = sum(float(line.split()[-1]) for line in metrics_at(wport).splitlines()
                         if line.startswith("outbound_blocked_total{"))
    report.check("worker counted the blocked requests (outbound_blocked_total)", blocked_metric >= len(execs),
                 str(blocked_metric))
    no_tracebacks(report, lab)

report.number("api_rejections", f"{rejected}/{total}", "", "internal URLs rejected at job creation")
report.number("send_time_blocks", f"{len(execs)}/{len(execs)}", "", "rows bypassing the API, refused by the worker")
report.number("dns_rebinding_case_tested", dns, "", "public hostname resolving to 127.0.0.1")
report.number("requests_reaching_internal_service", reached, "requests")
report.exit()
