"""SSRF guard: user-supplied URLs must never reach private/internal networks."""

import ipaddress
import json
import socket
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from db.models.webhook_delivery import WebhookDelivery, WebhookStatus
from metrics.prometheus import outbound_blocked_total
from utils import outbound
from utils.outbound import (
    BlockedDestinationError,
    check_url_static,
    is_public_ip,
    resolve_public,
    safe_request,
)

from tests.conftest import FakeRedis

PUBLIC_V4 = "93.184.216.34"


def fake_dns(mapping: dict[str, list[str]]):
    """getaddrinfo stand-in: host -> list of IPs; unknown hosts fail like real DNS."""
    calls: list[str] = []

    def getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        if host not in mapping:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in mapping[host]
        ]

    getaddrinfo.calls = calls
    return getaddrinfo


@pytest.fixture
def allow(monkeypatch):
    def _set(value: str):
        monkeypatch.setattr(outbound.config, "OUTBOUND_ALLOWED_HOSTS", value)
    _set("")
    return _set


def _blocked_count(source, reason):
    return outbound_blocked_total.labels(source=source, reason=reason)._value.get()


# ---------------------------------------------------------------- static check
class TestStaticCheck:
    @pytest.mark.parametrize("url", [
        "https://example.com",
        "http://example.com:8080/path?q=1",
        "https://api.example.com./x",           # trailing dot
        f"http://{PUBLIC_V4}/",
        "https://[2606:2800:220:1:248:1893:25c8:1946]/",
        "https://bücher.example/",              # IDN
    ])
    def test_public_urls_pass(self, url, allow):
        assert check_url_static(url)

    @pytest.mark.parametrize("url,reason", [
        ("ftp://example.com/", "invalid_scheme"),
        ("file:///etc/passwd", "invalid_scheme"),
        ("gopher://example.com/", "invalid_scheme"),
        ("http://", "missing_host"),
        ("http://example.com:99999/", "invalid_url"),
        ("http://user:pass@example.com/", "credentials_in_url"),
        ("http://user@example.com/", "credentials_in_url"),
        # loopback / private / link-local / metadata / CGNAT / unspecified
        ("http://127.0.0.1/", "private_address"),
        ("http://10.0.0.5/", "private_address"),
        ("http://172.16.3.4/", "private_address"),
        ("http://192.168.1.1/", "private_address"),
        ("http://169.254.169.254/latest/meta-data/", "private_address"),
        ("http://100.64.0.1/", "private_address"),
        ("http://0.0.0.0/", "private_address"),
        ("http://224.0.0.1/", "private_address"),
        ("http://[::1]/", "private_address"),
        ("http://[::]/", "private_address"),
        ("http://[fd00::1]/", "private_address"),
        ("http://[fe80::1]/", "private_address"),
        ("http://[::ffff:127.0.0.1]/", "private_address"),
        ("http://[::ffff:a9fe:a9fe]/", "private_address"),   # mapped 169.254.169.254
        ("http://[2002:7f00:1::]/", "private_address"),       # 6to4 of 127.0.0.1
        ("http://[64:ff9b::a00:1]/", "private_address"),      # NAT64 of 10.0.0.1
        # non-standard IPv4 notations resolvers accept
        ("http://2130706433/", "non_standard_ip"),
        ("http://0x7f000001/", "non_standard_ip"),
        ("http://0x7f.1/", "non_standard_ip"),
        ("http://127.1/", "non_standard_ip"),
        ("http://017700000001/", "non_standard_ip"),
        # internal names
        ("http://localhost/", "internal_hostname"),
        ("http://LOCALHOST./", "internal_hostname"),
        ("http://redis:6379/", "internal_hostname"),
        ("http://postgres:5432/", "internal_hostname"),
        ("http://api:8000/metrics", "internal_hostname"),
        ("http://foo.localhost/", "internal_hostname"),
        ("http://printer.local/", "internal_hostname"),
        ("http://metadata.google.internal/", "internal_hostname"),
        ("http://router.home.arpa/", "internal_hostname"),
    ])
    def test_blocked(self, url, reason, allow):
        with pytest.raises(BlockedDestinationError) as exc:
            check_url_static(url)
        assert exc.value.reason == reason

    def test_allowlisted_hostname_and_cidr(self, allow):
        allow("billing-svc, 10.1.0.0/16")
        assert check_url_static("http://billing-svc:9000/") == "billing-svc"
        assert check_url_static("http://10.1.2.3/")
        with pytest.raises(BlockedDestinationError):
            check_url_static("http://10.2.0.1/")      # outside the allowed CIDR
        with pytest.raises(BlockedDestinationError):
            check_url_static("http://redis/")         # not allowlisted


class TestIsPublicIp:
    @pytest.mark.parametrize("ip,expected", [
        (PUBLIC_V4, True), ("8.8.8.8", True), ("2606:4700::1111", True),
        ("127.0.0.1", False), ("10.1.1.1", False), ("169.254.0.1", False),
        ("100.100.100.200", False), ("255.255.255.255", False), ("239.1.1.1", False),
        ("::ffff:8.8.8.8", True), ("::ffff:10.0.0.1", False),
        ("2001::1", False),                              # Teredo
        ("64:ff9b::808:808", True), ("64:ff9b::7f00:1", False),
    ])
    def test_classification(self, ip, expected):
        assert is_public_ip(ipaddress.ip_address(ip)) is expected


# ------------------------------------------------------------ DNS-time check
class TestResolvePublic:
    def test_public_name(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"good.example": [PUBLIC_V4]}))
        assert [str(i) for i in resolve_public("good.example", 443)] == [PUBLIC_V4]

    @pytest.mark.parametrize("ips", [["127.0.0.1"], ["10.0.0.7"], ["169.254.169.254"], ["::1"],
                                     [PUBLIC_V4, "192.168.0.10"]])  # mixed records too
    def test_name_pointing_inside_is_blocked(self, ips, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"evil.example": ips}))
        with pytest.raises(BlockedDestinationError) as exc:
            resolve_public("evil.example", 80)
        assert exc.value.reason == "private_address"

    def test_dns_failure_is_a_connection_error_not_a_block(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({}))
        with pytest.raises(httpx.ConnectError):
            resolve_public("nx.example", 80)

    def test_allowlisted_cidr(self, monkeypatch, allow):
        allow("10.9.0.0/16")
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"svc.example": ["10.9.1.1"]}))
        assert resolve_public("svc.example", 80)


# ------------------------------------------------------------- the request
class Recorder:
    def __init__(self, status=200, headers=None):
        self.requests: list[httpx.Request] = []
        self.status, self.headers = status, headers or {}

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, headers=self.headers, text="ok")


class TestSafeRequest:
    def test_connects_to_the_vetted_ip_with_original_host_and_sni(self, monkeypatch, allow):
        dns = fake_dns({"api.example.com": [PUBLIC_V4]})
        monkeypatch.setattr(socket, "getaddrinfo", dns)
        rec = Recorder()
        resp = safe_request("GET", "https://api.example.com:8443/v1?x=1", source="job", timeout=5,
                            headers={"Host": "attacker-chosen"}, transport=httpx.MockTransport(rec))
        assert resp.status_code == 200
        req = rec.requests[0]
        assert req.url.host == PUBLIC_V4 and req.url.port == 8443 and req.url.path == "/v1"
        assert req.headers["host"] == "api.example.com:8443"   # user Host header can't override
        assert req.extensions["sni_hostname"] == "api.example.com"
        assert dns.calls == ["api.example.com"]  # resolved exactly once: no rebinding window

    def test_falls_back_to_next_vetted_address(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"dual.example": ["2606:4700::1111", PUBLIC_V4]}))
        hosts = []

        def handler(request):
            hosts.append(request.url.host)
            if ":" in request.url.host:
                raise httpx.ConnectError("network unreachable")
            return httpx.Response(200)

        assert safe_request("GET", "https://dual.example/", source="job", timeout=5,
                            transport=httpx.MockTransport(handler)).status_code == 200
        assert hosts == ["2606:4700::1111", PUBLIC_V4]

    def test_connect_error_when_every_address_fails(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"down.example": [PUBLIC_V4, "8.8.8.8"]}))

        def handler(request):
            raise httpx.ConnectError("refused")

        with pytest.raises(httpx.ConnectError):
            safe_request("GET", "http://down.example/", source="job", timeout=5,
                         transport=httpx.MockTransport(handler))

    def test_plain_http_has_no_sni(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"a.example": [PUBLIC_V4]}))
        rec = Recorder()
        safe_request("POST", "http://a.example/hook", source="webhook", timeout=5,
                     content="{}", transport=httpx.MockTransport(rec))
        assert "sni_hostname" not in rec.requests[0].extensions
        assert rec.requests[0].headers["host"] == "a.example"

    def test_idn_host_is_resolved_in_punycode(self, monkeypatch, allow):
        dns = fake_dns({"xn--bcher-kva.example": [PUBLIC_V4]})
        monkeypatch.setattr(socket, "getaddrinfo", dns)
        safe_request("GET", "https://bücher.example/", source="job", timeout=5,
                     transport=httpx.MockTransport(Recorder()))
        assert dns.calls == ["xn--bcher-kva.example"]

    def test_redirects_are_not_followed(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"r.example": [PUBLIC_V4]}))
        rec = Recorder(status=302, headers={"Location": "http://169.254.169.254/latest/"})
        resp = safe_request("GET", "http://r.example/", source="job", timeout=5,
                            transport=httpx.MockTransport(rec))
        assert resp.status_code == 302
        assert len(rec.requests) == 1  # never went to the Location

    def test_blocked_name_never_reaches_the_network_and_is_counted(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"evil.example": ["127.0.0.1"]}))
        rec = Recorder()
        before = _blocked_count("webhook", "private_address")
        with pytest.raises(BlockedDestinationError, match="Destination blocked"):
            safe_request("POST", "http://evil.example/", source="webhook", timeout=5,
                         transport=httpx.MockTransport(rec))
        assert rec.requests == []
        assert _blocked_count("webhook", "private_address") == before + 1

    def test_error_message_does_not_reveal_resolved_ip(self, monkeypatch, allow):
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"evil.example": ["10.20.30.40"]}))
        with pytest.raises(BlockedDestinationError) as exc:
            safe_request("GET", "http://evil.example/", source="job", timeout=5)
        assert "10.20.30.40" not in str(exc.value)

    def test_static_block_needs_no_dns(self, monkeypatch, allow):
        dns = fake_dns({})
        monkeypatch.setattr(socket, "getaddrinfo", dns)
        with pytest.raises(BlockedDestinationError):
            safe_request("GET", "http://redis:6379/", source="job", timeout=5)
        assert dns.calls == []

    def test_public_ip_literal_needs_no_dns(self, monkeypatch, allow):
        dns = fake_dns({})
        monkeypatch.setattr(socket, "getaddrinfo", dns)
        rec = Recorder()
        safe_request("GET", f"http://{PUBLIC_V4}/", source="job", timeout=5, transport=httpx.MockTransport(rec))
        assert dns.calls == [] and rec.requests[0].url.host == PUBLIC_V4

    def test_allowlisted_host_is_not_pinned(self, monkeypatch, allow):
        allow("billing-svc")
        dns = fake_dns({})
        monkeypatch.setattr(socket, "getaddrinfo", dns)
        rec = Recorder()
        safe_request("GET", "http://billing-svc:9000/x", source="job", timeout=5, transport=httpx.MockTransport(rec))
        assert rec.requests[0].url.host == "billing-svc" and dns.calls == []

    def test_ignores_proxy_environment(self, monkeypatch, allow):
        # A proxy would do its own DNS lookup and defeat the pinning.
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"a.example": [PUBLIC_V4]}))
        rec = Recorder()
        safe_request("GET", "http://a.example/", source="job", timeout=5, transport=httpx.MockTransport(rec))
        assert rec.requests[0].url.host == PUBLIC_V4


# ------------------------------------------------------- job creation (schema)
class TestJobSchema:
    def _api_job(self, url):
        from schemas.job import JobCreate
        return JobCreate(name="t", task_type="api_call", payload={"url": url, "method": "GET"})

    @pytest.mark.parametrize("url", ["http://redis:6379/", "http://169.254.169.254/", "http://127.1/",
                                     "http://[::1]/", "http://localhost:8000/api/v1/admin"])
    def test_api_call_url_is_checked(self, url, allow):
        with pytest.raises(ValueError, match="api_call url"):
            self._api_job(url)

    def test_api_call_public_url_ok(self, allow):
        assert self._api_job("https://api.example.com/data").payload["url"]

    def test_webhook_tricks_rejected(self, allow):
        from schemas.job import JobCreate
        for url in ["http://2130706433/", "http://metadata.google.internal/", "http://u:p@example.com/"]:
            with pytest.raises(ValueError, match="Webhook URL"):
                JobCreate(name="t", task_type="math", payload={"expression": "1+1"}, webhook_url=url)


# ------------------------------------------------- worker: permanent failure
class TestWorkerBlockedDestination:
    def test_goes_straight_to_dlq_without_retries(self, db, sample_job, fake_redis):
        from worker.worker import handle_failure

        ex = Execution(job_id=sample_job.id, execution_id="ssrf-1", status=ExecutionStatus.RUNNING,
                       attempt=1, started_at=datetime.now(UTC))
        db.add(ex)
        db.commit()
        err = BlockedDestinationError("private_address", "Destination blocked: URL must not point to a private or internal address")

        handle_failure(db, fake_redis, ex, sample_job, err, max_retries=3, base_delay=0)

        db.refresh(ex)
        assert ex.status == ExecutionStatus.FAILED
        assert fake_redis.zcard("queue:delayed:medium") == 0   # no retry scheduled
        dlq = db.query(DeadLetterJob).filter_by(execution_id="ssrf-1").one()
        assert "Destination blocked" in dlq.error
        evt = db.query(ExecutionEvent).filter_by(execution_id="ssrf-1", event_type="DLQ").one()
        assert json.loads(evt.metadata_json)["reason"] == "blocked_destination"

    def test_executor_does_not_trip_the_circuit_breaker(self, allow):
        from worker.executor import _execute_api_call

        job = MagicMock(id=1, payload={"url": "http://redis:6379/", "method": "GET"})
        cb = MagicMock()
        with patch("worker.executor.is_feature_enabled", return_value=True), \
             patch("worker.executor.CircuitBreaker", cb):
            with pytest.raises(BlockedDestinationError):
                _execute_api_call(job)
        cb.return_value.record_failure.assert_not_called()


# ------------------------------------------------------ webhook delivery
class TestWebhookBlocked:
    def _setup(self, db, url):
        db.add(Job(id=1, user_id=1, name="j", task_type="math", payload={"expression": "1+1"},
                   rate_limit_per_min=60, is_active=True, priority="MEDIUM", webhook_url=url))
        db.add(Execution(job_id=1, execution_id="wh-ssrf", status=ExecutionStatus.SUCCESS, attempt=1,
                         finished_at=datetime.now(UTC)))
        db.add(WebhookDelivery(job_id=1, execution_id="wh-ssrf", webhook_url=url, payload="{}",
                               status=WebhookStatus.PENDING, attempt=0, max_attempts=5,
                               next_attempt_at=datetime.now(UTC) - timedelta(seconds=5),
                               created_at=datetime.now(UTC)))
        db.commit()

    @pytest.mark.parametrize("url", ["http://127.0.0.1/hook", "http://evil.example/hook"])
    def test_blocked_webhook_fails_permanently(self, url, db_with_for_update, monkeypatch, allow):
        from services.webhook_service import deliver_pending_webhooks

        db = db_with_for_update
        monkeypatch.setattr(socket, "getaddrinfo", fake_dns({"evil.example": ["192.168.1.20"]}))
        self._setup(db, url)
        with patch("utils.outbound.httpx.Client") as client:
            deliver_pending_webhooks(db, FakeRedis())
        client.assert_not_called()   # nothing was sent

        d = db.query(WebhookDelivery).one()
        assert d.status == WebhookStatus.FAILED and d.last_error == "blocked_destination"
        evt = db.query(ExecutionEvent).filter_by(execution_id="wh-ssrf", event_type="WEBHOOK_FAILED").one()
        assert json.loads(evt.metadata_json)["reason"] == "blocked_destination"
