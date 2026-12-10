"""Tests for the RateLimitMiddleware and CorrelationIDMiddleware in main.py.

These tests use the FastAPI TestClient against the real app instance,
mocking only the Redis rate limiter and auth token decoder.
"""

import os
import sys
from unittest.mock import MagicMock, patch

# Env vars required before importing the app (JWT_SECRET_KEY, etc.)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")

# Prevent db.session from initializing real database engines
_mock_session = MagicMock()
_mock_session.get_db = MagicMock()
_mock_session.async_engine = MagicMock()
sys.modules.setdefault("db.session", _mock_session)

_mock_redis = MagicMock()
_mock_redis.redis_client = MagicMock()
sys.modules.setdefault("queues.redis_client", _mock_redis)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from queues.rate_limiter import RateLimitResult  # noqa: E402


def _allowed_result(limit: int = 100, remaining: int = 99, reset_at: int = 1700000060):
    return RateLimitResult(allowed=True, limit=limit, remaining=remaining, reset_at=reset_at)


def _blocked_result(limit: int = 100, reset_at: int = 1700000060):
    return RateLimitResult(allowed=False, limit=limit, remaining=0, reset_at=reset_at)


@pytest.fixture
def client():
    """Create a TestClient with mocked infrastructure."""
    # Import app after mocking modules
    from main import app
    return TestClient(app, raise_server_exceptions=False)


class TestRateLimitHeaders:
    """Authenticated endpoints should include X-RateLimit-* headers."""

    def test_authenticated_response_has_rate_limit_headers(self, client):
        """Successful authenticated request should have all 3 rate limit headers."""
        result = _allowed_result()
        with (
            patch("main.check_rate_limit", return_value=result),
            patch("main.decode_token", return_value=42),
        ):
            response = client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer fake-token"},
            )

        assert "X-RateLimit-Limit" in response.headers
        assert "X-RateLimit-Remaining" in response.headers
        assert "X-RateLimit-Reset" in response.headers
        assert response.headers["X-RateLimit-Limit"] == "100"
        assert response.headers["X-RateLimit-Remaining"] == "99"

    def test_429_includes_retry_after_and_rate_headers(self, client):
        """429 response should include Retry-After and X-RateLimit-* headers."""
        result = _blocked_result()
        with (
            patch("main.check_rate_limit", return_value=result),
            patch("main.decode_token", return_value=42),
        ):
            response = client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer fake-token"},
            )

        assert response.status_code == 429
        assert "Retry-After" in response.headers
        assert response.headers["X-RateLimit-Limit"] == "100"
        assert response.headers["X-RateLimit-Remaining"] == "0"
        body = response.json()
        assert body["error_code"] == "RATE_LIMITED"

    def test_503_on_redis_failure_for_writes(self, client):
        """Writes fail CLOSED when Redis is down: 503 with Retry-After."""
        with (
            patch("main.check_rate_limit", side_effect=ConnectionError("refused")),
            patch("main.decode_token", return_value=42),
        ):
            response = client.post(
                "/api/v1/jobs",
                json={"name": "x", "task_type": "math", "payload": {"expression": "1"}},
                headers={"Authorization": "Bearer fake-token"},
            )

        assert response.status_code == 503
        assert response.headers["Retry-After"] == "30"
        body = response.json()
        assert body["error_code"] == "SERVICE_UNAVAILABLE"

    def test_reads_fail_open_on_redis_failure(self, client):
        """Reads are served (unthrottled) when Redis is down, and counted."""
        from metrics.prometheus import api_rate_limit_fail_open_total

        before = api_rate_limit_fail_open_total._value.get()
        with (
            patch("main.check_rate_limit", side_effect=ConnectionError("refused")),
            patch("main.decode_token", return_value=42),
        ):
            response = client.get("/api/v1/jobs", headers={"Authorization": "Bearer fake-token"})

        assert response.status_code != 503  # reached the endpoint (401 here: fake token)
        assert api_rate_limit_fail_open_total._value.get() == before + 1

    def test_login_fails_closed_on_redis_failure(self, client):
        """Brute-force protection is never bypassed: login gets 503 without Redis."""
        with patch("main.check_rate_limit", side_effect=ConnectionError("refused")):
            response = client.post("/api/v1/auth/login", json={"username": "a", "password": "b"})
        assert response.status_code == 503


class TestAuthEndpoints:
    """Auth endpoints should use per-IP rate limiting."""

    def test_auth_endpoints_use_ip_key(self, client):
        """Login/register should rate limit by IP, not by user."""
        result = _allowed_result(limit=20, remaining=19)
        with patch("main.check_rate_limit", return_value=result) as mock_check:
            client.post(
                "/api/v1/auth/login",
                json={"username": "test", "password": "pass"},
            )

        # Verify check_rate_limit was called with IP-based key
        mock_check.assert_called_once()
        args = mock_check.call_args
        key = args[0][1] if len(args[0]) > 1 else args.kwargs.get("key", "")
        assert "api_rate:ip:" in key


class TestSkipPaths:
    """Non-API paths should bypass rate limiting entirely."""

    def test_health_no_rate_headers(self, client):
        """/health should not have rate limit headers."""
        with patch("main.check_rate_limit") as mock_check:
            response = client.get("/health")

        mock_check.assert_not_called()
        assert "X-RateLimit-Limit" not in response.headers

    def test_metrics_no_rate_headers(self, client):
        """/metrics should not have rate limit headers."""
        with patch("main.check_rate_limit") as mock_check:
            response = client.get("/metrics")

        mock_check.assert_not_called()
        assert "X-RateLimit-Limit" not in response.headers


class TestNoAuth:
    """Requests without auth should skip per-user rate limiting."""

    def test_no_auth_header_skips_rate_limit(self, client):
        """Missing Authorization header should not trigger rate limiting."""
        with patch("main.check_rate_limit") as mock_check:
            response = client.get("/api/v1/jobs")

        # No rate limit check — middleware lets auth dependency handle 401
        mock_check.assert_not_called()
        assert "X-RateLimit-Limit" not in response.headers

    def test_invalid_token_skips_rate_limit(self, client):
        """Invalid token should not trigger rate limiting."""
        with (
            patch("main.check_rate_limit") as mock_check,
            patch("main.decode_token", return_value=None),
        ):
            client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer invalid-token"},
            )

        mock_check.assert_not_called()


class TestFailOpen:
    """Unexpected middleware errors should fail open."""

    def test_fail_open_on_middleware_exception(self, client):
        """Unexpected error in middleware should not block the request."""
        with (
            patch("main.check_rate_limit", side_effect=RuntimeError("unexpected")),
            patch("main.decode_token", return_value=42),
        ):
            response = client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer fake-token"},
            )

        # Should not be 500 — middleware fails open
        assert response.status_code != 503
        assert "X-RateLimit-Limit" not in response.headers


class TestCorrelationID:
    """CorrelationIDMiddleware UUID validation tests."""

    def test_valid_uuid_preserved(self, client):
        """Valid X-Request-ID should be preserved in response."""
        valid_uuid = "550e8400-e29b-41d4-a716-446655440000"
        response = client.get("/health", headers={"X-Request-ID": valid_uuid})
        assert response.headers["X-Request-ID"] == valid_uuid

    def test_invalid_uuid_regenerated(self, client):
        """Invalid X-Request-ID should be replaced with a valid UUID."""
        response = client.get("/health", headers={"X-Request-ID": "not-a-uuid"})
        request_id = response.headers["X-Request-ID"]
        # Should be a valid UUID (not the original invalid value)
        assert request_id != "not-a-uuid"
        assert len(request_id) == 36  # UUID format

    def test_missing_request_id_generated(self, client):
        """Missing X-Request-ID should generate a new UUID."""
        response = client.get("/health")
        assert "X-Request-ID" in response.headers
        assert len(response.headers["X-Request-ID"]) == 36


class TestXForwardedFor:
    """X-Forwarded-For handling with TRUSTED_PROXY_COUNT."""

    def _login_key(self, client, xff: str, trusted: int = 1) -> str:
        result = _allowed_result(limit=20, remaining=19)
        with (
            patch("main.TRUSTED_PROXY_COUNT", trusted),
            patch("main.check_rate_limit", return_value=result) as mock_check,
        ):
            client.post(
                "/api/v1/auth/login",
                json={"username": "test", "password": "pass"},
                headers={"X-Forwarded-For": xff},
            )
        mock_check.assert_called_once()
        args = mock_check.call_args
        return args[0][1] if len(args[0]) > 1 else args.kwargs.get("key", "")

    def test_trusted_proxy_extracts_client_ip(self, client):
        """Behind one proxy that appends the client address, the LAST entry is the client."""
        assert self._login_key(client, "203.0.113.7").endswith(":203.0.113.7")

    def test_forged_entries_are_ignored(self, client):
        """A client can prepend anything; only the entry our proxy appended counts.

        Before the fix the second-to-last entry was used, so rotating a forged
        value gave every login attempt a fresh rate-limit bucket.
        """
        keys = {self._login_key(client, f"198.51.100.{i}, 203.0.113.7") for i in range(5)}
        assert keys == {"api_rate:ip:203.0.113.7"}

    def test_header_ignored_without_trusted_proxies(self, client):
        """TRUSTED_PROXY_COUNT=0 (direct exposure): the header is client-controlled, so it is ignored."""
        assert "198.51.100.9" not in self._login_key(client, "198.51.100.9", trusted=0)


class TestPrometheusCounters:
    """Rate limit events should increment Prometheus counters."""

    def test_429_increments_rejection_counter(self, client):
        """429 should increment api_rate_limit_rejections_total."""
        from metrics.prometheus import api_rate_limit_rejections_total

        before = api_rate_limit_rejections_total._value.get()
        result = _blocked_result()
        with (
            patch("main.check_rate_limit", return_value=result),
            patch("main.decode_token", return_value=42),
        ):
            client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer fake-token"},
            )

        after = api_rate_limit_rejections_total._value.get()
        assert after == before + 1

    def test_503_increments_redis_failure_counter(self, client):
        """Redis failure should increment api_rate_limit_redis_failures_total."""
        from metrics.prometheus import api_rate_limit_redis_failures_total

        before = api_rate_limit_redis_failures_total._value.get()
        with (
            patch("main.check_rate_limit", side_effect=ConnectionError("down")),
            patch("main.decode_token", return_value=42),
        ):
            client.get(
                "/api/v1/jobs",
                headers={"Authorization": "Bearer fake-token"},
            )

        after = api_rate_limit_redis_failures_total._value.get()
        assert after == before + 1
