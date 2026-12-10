#!/usr/bin/env python3
"""Post-deploy smoke test for the Job Scheduler.

Proves the whole pipeline works on a running deployment, end to end:

  API health (Postgres + Redis)  ->  log in  ->  create a job  ->  schedule it
  ->  scheduler creates an execution  ->  worker runs it  ->  SUCCESS, result 5
  ->  event timeline CREATED / STARTED / SUCCEEDED  ->  metrics endpoint up

The job is a pure ``math`` job, so the smoke test never calls an outside URL.
It is always deleted at the end, even when a step fails.

Usage:
    SMOKE_USERNAME=smoke SMOKE_PASSWORD=... python scripts/smoke_test.py \
        --base-url https://scheduler.example.com [--frontend-url ...] [--register]

``--register`` creates the smoke user if it doesn't exist yet - meant for CI
against a fresh database. Use a dedicated smoke user in real environments.
The password and access token are never printed.

Exit code: 0 if every step passed, 1 otherwise.

Note: a job only runs when its schedule fires, and cron has minute
granularity, so a run takes up to ~65s (next minute + up to 5s jitter).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

import httpx

API = "/api/v1"


class SmokeFailure(Exception):
    pass


@dataclass
class Report:
    steps: list[tuple[str, bool, float, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.steps) and all(passed for _, passed, _, _ in self.steps)

    def print(self, out=sys.stdout) -> None:
        for name, passed, ms, detail in self.steps:
            line = f"[{'PASS' if passed else 'FAIL'}] {name} ({ms:.0f} ms)"
            print(line + (f" - {detail}" if detail else ""), file=out)
        total = len(self.steps)
        passed = sum(1 for s in self.steps if s[1])
        print(f"\nSmoke test {'PASSED' if self.ok else 'FAILED'}: {passed}/{total} steps", file=out)


def _redact(text: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _body(resp: httpx.Response, *secrets: str) -> str:
    return _redact(resp.text[:200], *secrets)


@contextmanager
def _step(report: Report, name: str, secrets: tuple[str, ...]):
    started = time.perf_counter()
    detail = {"text": ""}
    try:
        yield detail
    except SmokeFailure as e:
        report.steps.append((name, False, (time.perf_counter() - started) * 1000, _redact(str(e), *secrets)))
        raise
    except httpx.HTTPError as e:
        report.steps.append((name, False, (time.perf_counter() - started) * 1000,
                             _redact(f"{type(e).__name__}: {e}", *secrets)))
        raise SmokeFailure(name) from e
    report.steps.append((name, True, (time.perf_counter() - started) * 1000, detail["text"]))


def run_smoke(
    client: httpx.Client,
    username: str,
    password: str,
    *,
    register: bool = False,
    timeout: float = 90.0,
    frontend: httpx.Client | None = None,
    poll_interval: float = 1.0,
    sleep=time.sleep,
) -> Report:
    """Run every step against ``client`` (base_url = the API). Never raises."""
    report = Report()
    secrets: tuple[str, ...] = (password,)
    job_id: int | None = None

    def step(name):
        return _step(report, name, secrets)

    try:
        with step("API health: Postgres and Redis up") as d:
            r = client.get("/health")
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code != 200 or body.get("postgres") != "up" or body.get("redis") != "up":
                raise SmokeFailure(f"HTTP {r.status_code}: {_body(r)}")
            d["text"] = f"status={body.get('status')}"

        if frontend is not None:
            with step("frontend serves the app") as d:
                r = frontend.get("/")
                if r.status_code != 200 or 'id="root"' not in r.text:
                    raise SmokeFailure(f"HTTP {r.status_code}")

        with step("log in as the smoke user") as d:
            r = client.post(f"{API}/auth/login", json={"username": username, "password": password})
            if r.status_code == 401 and register:
                r = client.post(f"{API}/auth/register", json={
                    "username": username, "email": f"{username}@example.com", "password": password})
                d["text"] = "registered new smoke user"
            if r.status_code != 200:
                raise SmokeFailure(f"HTTP {r.status_code}: {_body(r, password)}")
            token = r.json()["access_token"]
            secrets = (password, token)
            client.headers["Authorization"] = f"Bearer {token}"

        with step("create a math job (2+3)") as d:
            r = client.post(f"{API}/jobs", headers={"Idempotency-Key": f"smoke-{uuid.uuid4()}"}, json={
                "name": f"smoke-{uuid.uuid4().hex[:8]}", "task_type": "math",
                "payload": {"expression": "2+3"}, "priority": "HIGH"})
            if r.status_code not in (200, 201):
                raise SmokeFailure(f"HTTP {r.status_code}: {_body(r, *secrets)}")
            job_id = r.json()["id"]
            d["text"] = f"job {job_id}"

        with step("schedule it (runs at the next minute)") as d:
            r = client.post(f"{API}/jobs/{job_id}/schedule", json={"cron_expression": "* * * * *", "max_runs": 1})
            if r.status_code != 200:
                raise SmokeFailure(f"HTTP {r.status_code}: {_body(r, *secrets)}")
            d["text"] = f"next run {r.json().get('next_run_at')}"

        with step("scheduler + worker run it to SUCCESS") as d:
            deadline = time.monotonic() + timeout
            status, execution_id, execution, wait = None, None, None, poll_interval
            while time.monotonic() < deadline:
                r = client.get(f"{API}/admin/dlq/executions", params={"size": 20})
                if r.status_code != 200:
                    raise SmokeFailure(f"listing executions: HTTP {r.status_code}")
                mine = [e for e in r.json()["items"] if e["job_id"] == job_id]
                if mine:
                    execution = mine[0]
                    status, execution_id = execution["status"], execution["execution_id"]
                    if status == "SUCCESS":
                        break
                    if status == "FAILED":
                        raise SmokeFailure(f"execution {execution_id} FAILED: {mine[0].get('error')}")
                sleep(wait)
                wait = min(wait * 1.5, 3.0)
            else:
                raise SmokeFailure(f"not SUCCESS within {timeout:.0f}s (last status: {status or 'no execution yet'})")
            d["text"] = f"execution {execution_id}"

        with step("stored result is 2+3 = 5") as d:
            result = (execution or {}).get("result")
            if not isinstance(result, dict) or result.get("result") != 5:
                raise SmokeFailure(f"result was {result!r}")
            d["text"] = f"result {result['result']}"

        with step("event timeline CREATED -> STARTED -> SUCCEEDED") as d:
            r = client.get(f"{API}/admin/dlq/executions/{execution_id}/events")
            if r.status_code != 200:
                raise SmokeFailure(f"HTTP {r.status_code}")
            types = [e["event_type"] for e in r.json().get("events", [])]
            expected = ["CREATED", "STARTED", "SUCCEEDED"]
            if [t for t in types if t in expected] != expected:
                raise SmokeFailure(f"timeline was {types}")
            d["text"] = " -> ".join(types)

        with step("metrics endpoint up") as d:
            r = client.get("/metrics")
            if r.status_code != 200 or "# HELP" not in r.text:
                raise SmokeFailure(f"HTTP {r.status_code}")

        if frontend is not None:
            # What the browser does: call the API through the frontend's nginx.
            # A redirect here once broke the DLQ page (wrong host/port), and
            # API-only checks could not see it.
            with step("frontend proxy serves the API (DLQ list, no redirect)") as d:
                r = frontend.get(f"{API}/admin/dlq", follow_redirects=False,
                                 headers={"Authorization": client.headers["Authorization"]})
                if r.status_code != 200 or "items" not in r.json():
                    raise SmokeFailure(f"HTTP {r.status_code} {r.headers.get('location', '')}")
                d["text"] = f"{len(r.json()['items'])} DLQ entries"

            # The dashboard's queue figures: proxied API -> worker. It used to
            # point at localhost inside the API container and always failed.
            with step("dashboard worker metrics load through the frontend proxy") as d:
                r = frontend.get(f"{API}/worker/metrics", follow_redirects=False,
                                 headers={"Authorization": client.headers["Authorization"]})
                if r.status_code != 200 or "# HELP" not in r.text:
                    raise SmokeFailure(f"HTTP {r.status_code}: {_body(r, *secrets)}")
    except SmokeFailure:
        pass  # already recorded; later steps are skipped
    finally:
        if job_id is not None:
            try:
                with step("clean up: delete the smoke job"):
                    r = client.delete(f"{API}/jobs/{job_id}")
                    if r.status_code not in (200, 204):
                        raise SmokeFailure(f"HTTP {r.status_code}: job {job_id} left behind")
            except SmokeFailure:
                pass
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job Scheduler post-deploy smoke test")
    parser.add_argument("--base-url", default=os.getenv("SMOKE_BASE_URL", "http://localhost:8000"))
    parser.add_argument("--frontend-url", default=os.getenv("SMOKE_FRONTEND_URL"))
    parser.add_argument("--timeout", type=float, default=float(os.getenv("SMOKE_TIMEOUT", "90")),
                        help="seconds to wait for the job to succeed (cron fires once a minute)")
    parser.add_argument("--register", action="store_true",
                        help="create the smoke user if missing (CI against a fresh database)")
    args = parser.parse_args(argv)

    username, password = os.getenv("SMOKE_USERNAME"), os.getenv("SMOKE_PASSWORD")
    if not username or not password:
        print("SMOKE_USERNAME and SMOKE_PASSWORD must be set", file=sys.stderr)
        return 2

    print(f"Smoke test against {args.base_url} as '{username}'")
    with httpx.Client(base_url=args.base_url, timeout=15) as client:
        frontend = httpx.Client(base_url=args.frontend_url, timeout=15) if args.frontend_url else None
        try:
            report = run_smoke(client, username, password, register=args.register,
                               timeout=args.timeout, frontend=frontend)
        finally:
            if frontend is not None:
                frontend.close()
    report.print()
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
