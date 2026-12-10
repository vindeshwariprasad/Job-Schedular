"""Authorization: no user can read or change another user's data, roles are
enforced, forged tokens are refused, and the API never answers 500.

User A owns a job, schedule, failed execution, DLQ entry and webhook delivery.
User B (USER), user C (VIEWER) and callers with bad tokens try to read,
change, delete or replay A's data and to reach admin-only endpoints.
"""

import uuid

import httpx
from lab import Infra, Lab, Report, no_tracebacks

report = Report("authz", "every cross-user / role-escalation / bad-token attempt is refused; no 5xx")
statuses: list[int] = []

with Infra("authz") as db, Lab(db, "authz") as lab:
    _, api = lab.api()
    c = httpx.Client(base_url=f"{api}/api/v1", timeout=15)

    def call(method, path, headers, **kw):
        r = c.request(method, path, headers=headers, **kw)
        statuses.append(r.status_code)
        return r

    def register(prefix, role=None):
        n = prefix + uuid.uuid4().hex[:6]
        body = c.post("/auth/register", json={"username": n, "email": f"{n}@example.com",
                                              "password": "Authz" + uuid.uuid4().hex[:8] + "A1"}).json()
        if role:
            db.sql("UPDATE users SET role=%s WHERE id=%s", (role, body["user"]["id"]))
        return {"Authorization": "Bearer " + body["access_token"]}, body["user"]["id"]

    ha, _ = register("owner")
    hb, ub = register("intruder")
    hc, _ = register("viewer", role="VIEWER")

    jid = call("POST", "/jobs", ha, json={"name": "secret-job", "task_type": "math",
                                          "payload": {"expression": "1+1"},
                                          "webhook_url": "https://example.com/h"}).json()["id"]
    call("POST", f"/jobs/{jid}/schedule", ha, json={"cron_expression": "0 3 * * *"})
    ex = f"a-exec-{jid}"
    db.sql("INSERT INTO executions (job_id, execution_id, status, attempt) VALUES (%s, %s, 'FAILED', 3)", (jid, ex))
    db.sql("INSERT INTO dead_letter_jobs (job_id, execution_id, payload, error) VALUES (%s, %s, '{}', 'x')", (jid, ex))
    db.sql("INSERT INTO webhook_deliveries (job_id, execution_id, webhook_url, payload, status, attempt, max_attempts)"
           " VALUES (%s, %s, 'https://example.com/h', '{}', 'DELIVERED', 1, 5)", (jid, ex))

    attempts = refused = 0

    def expect_refused(label, r, allowed=(401, 403, 404)):
        global attempts, refused
        attempts += 1
        refused += r.status_code in allowed
        report.check(label, r.status_code in allowed, str(r.status_code))

    # Cross-user access (IDOR)
    for method, path, kw in [("GET", f"/jobs/{jid}", {}), ("GET", f"/jobs/{jid}/dependents", {}),
                             ("GET", f"/jobs/{jid}/webhook-deliveries", {}), ("GET", f"/jobs/{jid}/schedule", {}),
                             ("PATCH", f"/jobs/{jid}/schedule/pause", {}), ("PATCH", f"/jobs/{jid}/schedule/resume", {}),
                             ("DELETE", f"/jobs/{jid}/schedule", {}),
                             ("POST", f"/jobs/{jid}/schedule", {"json": {"cron_expression": "* * * * *"}}),
                             ("DELETE", f"/jobs/{jid}", {}), ("POST", f"/admin/dlq/{ex}/replay", {}),
                             ("GET", f"/admin/dlq/executions/{ex}/events", {})]:
        expect_refused(f"user B {method} {path.replace(str(jid), '{A}')}", call(method, path, hb, **kw))
    for path in ("/jobs", "/admin/dlq/", "/admin/dlq/executions"):
        items = call("GET", path, hb).json()["items"]
        report.check(f"user B list {path} contains none of A's data", items == [], f"{len(items)} items")
    r = call("POST", "/jobs", hb, json={"name": "p", "task_type": "math", "payload": {"expression": "1"},
                                         "depends_on_job_ids": [jid]})
    expect_refused("user B can't make a job depend on A's job", r)

    # A's data unchanged
    report.check("A's job still exists", call("GET", f"/jobs/{jid}", ha).status_code == 200)
    sched = call("GET", f"/jobs/{jid}/schedule", ha).json()
    report.check("A's schedule unchanged", sched["status"] == "active" and sched["cron_expression"] == "0 3 * * *")
    report.check("A's DLQ entry not replayed",
                 db.one("SELECT count(*) FROM dead_letter_jobs WHERE execution_id=%s", (ex,)) == 1)

    # Admin-only endpoints as a normal USER
    for method, path, kw in [("GET", "/admin/audit-log", {}), ("PATCH", f"/admin/users/{ub}/role",
                             {"json": {"role": "ADMIN"}}), ("GET", "/admin/features", {}),
                             ("PATCH", "/admin/features/CANARY_ENABLED", {"json": {"enabled": False}}),
                             ("GET", "/admin/dlq/global-stats", {}), ("GET", "/admin/dlq/queues", {}),
                             ("GET", "/admin/dlq/queues/details", {}), ("GET", "/admin/dlq/slo", {})]:
        expect_refused(f"USER denied {method} {path}", call(method, path, hb, **kw), (401, 403))
    report.check("USER could not make itself ADMIN", db.one("SELECT role FROM users WHERE id=%s", (ub,)) == "USER")

    # VIEWER: read yes, write no
    expect_refused("VIEWER can't create jobs", call("POST", "/jobs", hc, json={
        "name": "v", "task_type": "math", "payload": {"expression": "1"}}), (403,))
    report.check("VIEWER can read its own job list", call("GET", "/jobs", hc).status_code == 200)

    # Bad tokens
    bad_tokens = {"no token": {}, "forged signature": {"Authorization":
                  "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.invalidsignature"},
                  "alg=none": {"Authorization": "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0."},
                  "garbage": {"Authorization": "Bearer x"}, "wrong scheme": {"Authorization": "Basic abc"}}
    for label, h in bad_tokens.items():
        for path in ("/jobs", "/admin/dlq/executions", "/auth/me"):
            expect_refused(f"{label}: GET {path}", call("GET", path, h), (401,))

    # Username enumeration: "no such user" must cost the same as "wrong password".
    import statistics
    import time

    known = "timing" + uuid.uuid4().hex[:6]
    c.post("/auth/register", json={"username": known, "email": f"{known}@example.com",
                                   "password": "Timing" + uuid.uuid4().hex[:8] + "A1"})

    def login_ms(username, n=5):
        times = []
        for _ in range(n):
            t = time.perf_counter()
            r = call("POST", "/auth/login", {}, json={"username": username, "password": "WrongPass9"})
            times.append((time.perf_counter() - t) * 1000)
            assert r.status_code == 401
        return statistics.median(times)

    login_ms("no_such_user_x", 1)  # warm-up
    unknown_ms, wrong_ms = login_ms("no_such_user_x"), login_ms(known)
    report.check("unknown username takes as long as a wrong password (no user enumeration)",
                 unknown_ms > wrong_ms * 0.5, f"unknown={unknown_ms:.0f}ms wrong-password={wrong_ms:.0f}ms")

    five = [s for s in statuses if s >= 500]
    report.check(f"no 5xx across {len(statuses)} requests", not five, str(five[:3]))
    no_tracebacks(report, lab)

report.number("unauthorized_attempts_refused", f"{refused}/{attempts}", "")
report.number("requests_total", len(statuses), "requests")
report.number("server_errors", len([s for s in statuses if s >= 500]), "5xx")
report.number("login_unknown_user_median", round(unknown_ms), "ms", "median of 5, wrong password")
report.number("login_wrong_password_median", round(wrong_ms), "ms", "median of 5; equal timing = no user enumeration")
report.exit()
