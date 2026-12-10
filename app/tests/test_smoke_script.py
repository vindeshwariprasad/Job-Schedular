"""Tests for scripts/smoke_test.py against a simulated API (httpx.MockTransport)."""

import importlib.util
import io
import json
import sys
from pathlib import Path

import httpx
import pytest

_SPEC = importlib.util.spec_from_file_location(
    "smoke_test", Path(__file__).resolve().parents[2] / "scripts" / "smoke_test.py")
smoke = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("smoke_test", smoke)  # dataclasses resolve the module via sys.modules
_SPEC.loader.exec_module(smoke)

PASSWORD = "SmokePass123"
TOKEN = "tok-SECRET-123"


class FakeAPI:
    """Minimal stand-in for the real API, with knobs for failure scenarios."""

    def __init__(self, *, user_exists=True, health=None, statuses=("RUNNING", "SUCCESS"),
                 events=("CREATED", "STARTED", "SUCCEEDED"), delete_status=204, echo_secrets=False,
                 result=None):
        self.user_exists = user_exists
        self.health = health or {"status": "healthy", "postgres": "up", "redis": "up"}
        self.statuses = list(statuses)
        self.events = list(events)
        self.delete_status = delete_status
        self.echo_secrets = echo_secrets
        self.result = result if result is not None else {"expression": "2+3", "result": 5}
        self.calls: list[tuple[str, str]] = []
        self.deleted: list[int] = []
        self.auth_headers: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        self.auth_headers.append(request.headers.get("authorization"))
        if path == "/health":
            ok = self.health.get("postgres") == "up"
            return httpx.Response(200 if ok else 503, json=self.health)
        if path == "/api/v1/auth/login":
            if not self.user_exists:
                body = {"detail": f"bad credentials for {json.loads(request.content)['password']}"} \
                    if self.echo_secrets else {"detail": "bad credentials"}
                return httpx.Response(401, json=body)
            return httpx.Response(200, json={"access_token": TOKEN})
        if path == "/api/v1/auth/register":
            self.user_exists = True
            return httpx.Response(200, json={"access_token": TOKEN, "user": {"id": 1}})
        if path == "/api/v1/jobs" and method == "POST":
            return httpx.Response(200, json={"id": 7})
        if path == "/api/v1/jobs/7/schedule":
            return httpx.Response(200, json={"next_run_at": "2026-01-01T00:01:00Z"})
        if path == "/api/v1/admin/dlq/executions":
            if not self.statuses:
                return httpx.Response(200, json={"items": []})
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            item = {"job_id": 7, "execution_id": "e-1", "status": status,
                    "error": f"boom {TOKEN}" if self.echo_secrets else "boom",
                    "result": self.result if status == "SUCCESS" else None}
            return httpx.Response(200, json={"items": [item, {"job_id": 99, "execution_id": "x", "status": "SUCCESS"}]})
        if path == "/api/v1/admin/dlq/executions/e-1/events":
            return httpx.Response(200, json={"events": [{"event_type": t} for t in self.events]})
        if path == "/metrics":
            return httpx.Response(200, text="# HELP job_success_total ...\n")
        if path == "/api/v1/jobs/7" and method == "DELETE":
            self.deleted.append(7)
            return httpx.Response(self.delete_status)
        return httpx.Response(404)


def run(api: FakeAPI, **kw) -> "smoke.Report":
    client = httpx.Client(transport=httpx.MockTransport(api.handler), base_url="http://api")
    kw.setdefault("timeout", 5)
    return smoke.run_smoke(client, "smoke", PASSWORD, sleep=lambda s: None, **kw)


def names(report):
    return [(n, ok) for n, ok, _, _ in report.steps]


def printed(report) -> str:
    out = io.StringIO()
    report.print(out)
    return out.getvalue()


class TestHappyPath:
    def test_all_steps_pass_and_job_is_cleaned_up(self):
        api = FakeAPI()
        report = run(api)
        assert report.ok
        assert all(ok for _, ok in names(report))
        assert [n for n, _ in names(report)][-1] == "clean up: delete the smoke job"
        assert api.deleted == [7]
        assert f"Bearer {TOKEN}" in api.auth_headers  # authenticated calls

    def test_registers_the_smoke_user_only_when_allowed(self):
        api = FakeAPI(user_exists=False)
        report = run(api, register=True)
        assert report.ok
        assert ("POST", "/api/v1/auth/register") in api.calls

    def test_existing_user_is_not_re_registered(self):
        api = FakeAPI(user_exists=True)
        run(api, register=True)
        assert ("POST", "/api/v1/auth/register") not in api.calls

    @staticmethod
    def _frontend(dlq_status=200, metrics_status=200):
        def handler(r):
            if r.url.path == "/api/v1/worker/metrics":
                if metrics_status != 200:  # e.g. the old proxy to localhost inside the API container
                    return httpx.Response(metrics_status, json={"detail": {"error_code": "INTERNAL_ERROR"}})
                return httpx.Response(200, text="# HELP job_executions_total x\njob_executions_total 1.0\n")
            if r.url.path == "/api/v1/admin/dlq":
                if dlq_status != 200:  # e.g. the old redirect to the wrong host/port
                    return httpx.Response(dlq_status, headers={"location": "http://127.0.0.1/api/v1/admin/dlq/"})
                assert r.headers.get("authorization", "").startswith("Bearer ")
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, text='<div id="root"></div>')
        return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://fe")

    def test_optional_frontend_checks(self):
        report = run(FakeAPI(), frontend=self._frontend())
        assert ("frontend serves the app", True) in names(report)
        assert ("frontend proxy serves the API (DLQ list, no redirect)", True) in names(report)
        assert ("dashboard worker metrics load through the frontend proxy", True) in names(report)
        assert report.ok

    @pytest.mark.parametrize("status", [500, 503])
    def test_unreachable_worker_metrics_fail_the_smoke_test(self, status):
        report = run(FakeAPI(), frontend=self._frontend(metrics_status=status))
        assert ("dashboard worker metrics load through the frontend proxy", False) in names(report)
        assert not report.ok

    def test_redirect_through_the_frontend_proxy_fails_the_smoke_test(self):
        report = run(FakeAPI(), frontend=self._frontend(dlq_status=307))
        assert ("frontend proxy serves the API (DLQ list, no redirect)", False) in names(report)
        assert not report.ok


class TestFailures:
    def test_health_down_stops_early(self):
        api = FakeAPI(health={"status": "unhealthy", "postgres": "down", "redis": "up"})
        report = run(api)
        assert not report.ok
        assert names(report) == [("API health: Postgres and Redis up", False)]
        assert api.deleted == []  # nothing was created

    def test_login_refused_without_register(self):
        api = FakeAPI(user_exists=False)
        report = run(api, register=False)
        assert names(report)[-1] == ("log in as the smoke user", False)
        assert ("POST", "/api/v1/jobs") not in api.calls

    def test_failed_execution_fails_fast_but_still_cleans_up(self):
        api = FakeAPI(statuses=("RUNNING", "FAILED"))
        report = run(api)
        assert ("scheduler + worker run it to SUCCESS", False) in names(report)
        assert "FAILED" in report.steps[-2][3]
        assert api.deleted == [7]
        assert names(report)[-1] == ("clean up: delete the smoke job", True)

    def test_timeout_reports_last_status_and_cleans_up(self):
        api = FakeAPI(statuses=("RUNNING",))
        report = run(api, timeout=0.05)
        failed = [s for s in report.steps if not s[1]][0]
        assert failed[0] == "scheduler + worker run it to SUCCESS"
        assert "last status: RUNNING" in failed[3]
        assert api.deleted == [7]

    def test_never_ran(self):
        api = FakeAPI(statuses=())
        report = run(api, timeout=0.05)
        assert "no execution yet" in [s for s in report.steps if not s[1]][0][3]

    def test_incomplete_timeline_fails(self):
        api = FakeAPI(events=("CREATED", "STARTED"))
        report = run(api)
        assert ("event timeline CREATED -> STARTED -> SUCCEEDED", False) in names(report)

    @pytest.mark.parametrize("result", [{"expression": "2+3", "result": 4}, "5", {"truncated": True}])
    def test_wrong_or_missing_result_fails(self, result):
        api = FakeAPI(result=result)
        report = run(api)
        assert ("stored result is 2+3 = 5", False) in names(report)
        assert api.deleted == [7]

    def test_cleanup_failure_fails_the_run(self):
        api = FakeAPI(delete_status=500)
        report = run(api)
        assert not report.ok
        assert names(report)[-1] == ("clean up: delete the smoke job", False)

    def test_network_error_is_reported_not_raised(self):
        def down(request):
            raise httpx.ConnectError("connection refused")

        client = httpx.Client(transport=httpx.MockTransport(down), base_url="http://api")
        report = smoke.run_smoke(client, "smoke", PASSWORD, timeout=1, sleep=lambda s: None)
        assert not report.ok
        assert "ConnectError" in report.steps[0][3]


class TestSecrets:
    def test_password_and_token_never_printed(self):
        # Even when error bodies echo the secrets back.
        api = FakeAPI(user_exists=False, echo_secrets=True)
        text = printed(run(api, register=False))
        assert PASSWORD not in text

        api = FakeAPI(statuses=("FAILED",), echo_secrets=True)
        text = printed(run(api))
        assert TOKEN not in text and "***" in text


class TestMain:
    def test_requires_credentials(self, monkeypatch, capsys):
        monkeypatch.delenv("SMOKE_USERNAME", raising=False)
        monkeypatch.delenv("SMOKE_PASSWORD", raising=False)
        assert smoke.main(["--base-url", "http://nowhere"]) == 2

    def test_exit_code_reflects_result(self, monkeypatch):
        monkeypatch.setenv("SMOKE_USERNAME", "smoke")
        monkeypatch.setenv("SMOKE_PASSWORD", PASSWORD)
        good = smoke.Report(steps=[("x", True, 1.0, "")])
        bad = smoke.Report(steps=[("x", False, 1.0, "")])
        monkeypatch.setattr(smoke, "run_smoke", lambda *a, **k: good)
        assert smoke.main(["--base-url", "http://nowhere"]) == 0
        monkeypatch.setattr(smoke, "run_smoke", lambda *a, **k: bad)
        assert smoke.main(["--base-url", "http://nowhere"]) == 1

    def test_empty_report_is_not_ok(self):
        assert not smoke.Report().ok


@pytest.mark.parametrize("text,secret,expected", [("a SECRET b", "SECRET", "a *** b"), ("x", "", "x")])
def test_redact(text, secret, expected):
    assert smoke._redact(text, secret) == expected
