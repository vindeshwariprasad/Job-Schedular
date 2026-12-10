"""Keyset (cursor) pagination: deep pages are as fast as the first page, every
row is returned exactly once, and tampered cursors are rejected safely.

One user owns 50,000 jobs (bulk-inserted), another owns 50. Measures API
latency of the first page vs a page ~49,980 rows deep, and compares the
database execution time of keyset vs the old OFFSET query at the same depth.
"""

import base64
import json
import re
import statistics
import time
import uuid

import httpx
from lab import Infra, Lab, Report, no_tracebacks

ROWS = 50_000

report = Report("pagination", "deep pages cost the same as the first page; no duplicates/skips; bad cursors -> 400")
report.settings = {"rows_big_user": ROWS, "rows_small_user": 50, "page_size": 20, "timing_samples": 15}


def rows_read(plan: str) -> int | None:
    """Rows produced by the first scan node (what the query had to read)."""
    for line in plan.splitlines():
        if "Scan" in line and "actual" in line:
            m = re.search(r"actual time=\S+ rows=(\d+)", line)
            return int(m.group(1)) if m else None
    return None


def cursor_token(payload) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()


with Infra("page") as db, Lab(db, "pagination") as lab:
    _, api = lab.api()
    c = httpx.Client(base_url=f"{api}/api/v1", timeout=30)

    def register(prefix):
        n = prefix + uuid.uuid4().hex[:6]
        body = c.post("/auth/register", json={"username": n, "email": f"{n}@example.com",
                                              "password": "Page" + uuid.uuid4().hex[:8] + "A1"}).json()
        return {"Authorization": "Bearer " + body["access_token"]}, body["user"]["id"]

    ha, ua = register("big")
    hb, ub = register("small")
    for uid, prefix, n in ((ua, "job-", ROWS), (ub, "b-job-", 50)):
        db.sql("INSERT INTO jobs (user_id, name, task_type, payload, priority, rate_limit_per_min, is_active) "
               "SELECT %s, %s || g, 'math', '{\"expression\":\"1+1\"}', 'MEDIUM', 60, true "
               "FROM generate_series(1, %s) g", (uid, prefix, n))
    db.sql("ANALYZE jobs")

    def timed(params, headers, n=15):
        times = []
        for _ in range(n):
            t = time.perf_counter()
            r = c.get("/jobs", params=params, headers=headers)
            times.append((time.perf_counter() - t) * 1000)
        return r, statistics.median(times)

    first, t_first = timed({"size": 20}, ha)
    min_id = db.one("SELECT min(id) FROM jobs WHERE user_id=%s", (ua,))
    deep, t_deep = timed({"size": 20, "cursor": cursor_token({"v": 1, "r": "jobs", "id": min_id + 21})}, ha)
    report.check("first page and a page ~49,980 rows deep both return 20 items",
                 first.status_code == deep.status_code == 200 and len(deep.json()["items"]) == 20)
    report.check("deep page about as fast as the first page (API median)", t_deep < t_first * 2 + 10,
                 f"first={t_first:.1f}ms deep={t_deep:.1f}ms")

    def explain(query, params, n=7):
        """EXPLAIN ANALYZE n times: (last plan, median execution ms). One run is too noisy to quote."""
        times, text = [], ""
        for _ in range(n):
            text = "\n".join(r[0] for r in db.sql("EXPLAIN (ANALYZE, BUFFERS) " + query, params))
            times.append(float(text.split("Execution Time:")[1].split()[0]))
        return text, round(statistics.median(times), 3)

    plan, key_ms = explain("SELECT * FROM jobs WHERE user_id=%s AND id < %s ORDER BY id DESC LIMIT 21",
                           (ua, min_id + 21))
    off_plan, off_ms = explain("SELECT * FROM jobs WHERE user_id=%s ORDER BY id DESC OFFSET %s LIMIT 20", (ua, ROWS - 40))
    scan = next((ln for ln in plan.splitlines() if "Index Scan" in ln), "")
    report.check("deep keyset page = index scan, no sort, no sequential scan",
                 bool(scan) and "Sort" not in plan and "Seq Scan" not in plan, scan.strip()[:100])
    report.check("deep keyset page reads only 21 rows (not ~49,980)", "rows=21 loops=1" in scan.split("actual")[-1])
    report.check("keyset faster than OFFSET at the same depth", key_ms < off_ms,
                 f"keyset={key_ms:.2f}ms offset={off_ms:.2f}ms")

    seen, cur = [], None
    while True:
        body = c.get("/jobs", params={"size": 7, **({"cursor": cur} if cur else {})}, headers=hb).json()
        seen += [j["id"] for j in body["items"]]
        cur = body["next_cursor"]
        if not cur:
            break
    report.check("walking 50 jobs 7 per page: each exactly once, newest first",
                 len(seen) == 50 and len(set(seen)) == 50 and seen == sorted(seen, reverse=True))

    stolen_cursor = c.get("/jobs", params={"size": 1}, headers=ha).json()["next_cursor"]
    stolen = c.get("/jobs", params={"cursor": stolen_cursor, "size": 100}, headers=hb).json()["items"]
    report.check("another user's cursor leaks nothing", all(j["name"].startswith("b-job-") for j in stolen))

    attacks = {"garbage": "!!!!", "sql in id": cursor_token({"v": 1, "r": "jobs", "id": "1 OR 1=1"}),
               "negative id": cursor_token({"v": 1, "r": "jobs", "id": -1}),
               "int overflow": cursor_token({"v": 1, "r": "jobs", "id": 10**30}),
               "float id": cursor_token({"v": 1, "r": "jobs", "id": 1.5}),
               "nested object": cursor_token({"v": 1, "r": "jobs", "id": {"$gt": 0}}),
               "wrong version": cursor_token({"v": 99, "r": "jobs", "id": 5}),
               "other list's cursor": cursor_token({"v": 1, "r": "executions", "id": 5}),
               "null bytes": base64.urlsafe_b64encode(b"\x00\x00\x00").decode()}
    refused = 0
    for token in attacks.values():
        r = c.get("/jobs", params={"cursor": token}, headers=ha)
        refused += r.status_code == 400 and r.json()["detail"]["error_code"] == "INVALID_CURSOR"
    report.check(f"tampered cursors rejected with 400 INVALID_CURSOR ({len(attacks)} kinds)",
                 refused == len(attacks), f"{refused}/{len(attacks)}")
    for name, params in {"cursor > 256 chars": {"cursor": "a" * 300}, "size=1e9": {"size": 10**9},
                         "size=-1": {"size": -1}}.items():
        report.check(f"invalid parameter rejected: {name}", c.get("/jobs", params=params, headers=ha).status_code
                     == 422)
    no_tracebacks(report, lab)

report.number("api_first_page_median", round(t_first, 1), "ms", "15 requests, local API process")
report.number("api_deep_page_median", round(t_deep, 1), "ms", f"~{ROWS - 20:,} rows deep")
report.number("db_keyset_deep_page", key_ms, "ms", "EXPLAIN ANALYZE, median of 7")
report.number("db_offset_same_depth", off_ms, "ms", "old OFFSET query, same depth, median of 7")
report.number("rows_read_keyset", rows_read(plan), "rows", "deep page")
report.number("rows_read_offset", rows_read(off_plan), "rows", "same page with OFFSET")
report.number("keyset_speedup_vs_offset", round(off_ms / key_ms, 1) if key_ms else None, "x",
              "NOISY: keyset time is ~0.1ms, so the ratio swings run to run; quote absolute times + rows read")
report.number("cursor_attacks_rejected", f"{refused}/{len(attacks)}", "")
report.exit()
