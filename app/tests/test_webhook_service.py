"""Tests for webhook delivery service."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.webhook_delivery import WebhookDelivery, WebhookStatus

from tests.conftest import FakeRedis


def _create_job(db, webhook_url="https://hooks.example.com/webhook", job_id=1):
    job = Job(
        id=job_id,
        user_id=1,
        name="Webhook Job",
        task_type="string_manipulation",
        payload={"input": "hello"},
        rate_limit_per_min=60,
        is_active=True,
        priority="MEDIUM",
        webhook_url=webhook_url,
    )
    db.add(job)
    db.commit()
    return job


def _create_execution(db, job_id=1, execution_id="exec-wh-001", status=ExecutionStatus.SUCCESS):
    ex = Execution(
        job_id=job_id,
        execution_id=execution_id,
        trace_id="trace-wh-001",
        status=status,
        attempt=1,
        finished_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )
    db.add(ex)
    db.commit()
    return ex


# ═══════════════════════════════════════════════
# Delivery creation tests
# ═══════════════════════════════════════════════

class TestWebhookDeliveryCreation:

    def test_create_delivery_on_success(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        ex = _create_execution(db, job_id=job.id)

        from services.webhook_service import create_webhook_delivery
        create_webhook_delivery(db, job, ex, result_data={"output": "HELLO"})
        db.commit()

        deliveries = db.query(WebhookDelivery).all()
        assert len(deliveries) == 1
        d = deliveries[0]
        assert d.job_id == job.id
        assert d.execution_id == ex.execution_id
        assert d.webhook_url == "https://hooks.example.com/webhook"
        assert d.status == WebhookStatus.PENDING
        assert d.attempt == 0
        assert '"output": "HELLO"' in d.payload

    def test_create_delivery_on_dlq(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        ex = _create_execution(db, job_id=job.id, status=ExecutionStatus.FAILED)
        ex.error = "Max retries exhausted"
        db.commit()

        from services.webhook_service import create_webhook_delivery
        create_webhook_delivery(db, job, ex)
        db.commit()

        deliveries = db.query(WebhookDelivery).all()
        assert len(deliveries) == 1
        assert '"error": "Max retries exhausted"' in deliveries[0].payload

    def test_no_delivery_when_no_webhook_url(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db, webhook_url=None)
        ex = _create_execution(db, job_id=job.id)

        from services.webhook_service import create_webhook_delivery
        create_webhook_delivery(db, job, ex)
        db.commit()

        assert db.query(WebhookDelivery).count() == 0

    def test_create_delivery_never_raises(self, db_with_for_update):
        """create_webhook_delivery catches all exceptions."""
        db = db_with_for_update
        job = _create_job(db)
        ex = _create_execution(db, job_id=job.id)

        from services.webhook_service import create_webhook_delivery
        # Force an internal error by passing bad data
        with patch("services.webhook_service.json.dumps", side_effect=TypeError("bad")):
            create_webhook_delivery(db, job, ex)
        # Should not raise


# ═══════════════════════════════════════════════
# Delivery execution tests
# ═══════════════════════════════════════════════

class TestWebhookDeliveryExecution:

    def _create_pending_delivery(self, db, job_id=1, execution_id="exec-wh-001"):
        d = WebhookDelivery(
            job_id=job_id,
            execution_id=execution_id,
            webhook_url="https://hooks.example.com/webhook",
            payload='{"event":"execution.completed"}',
            status=WebhookStatus.PENDING,
            attempt=0,
            max_attempts=5,
            next_attempt_at=datetime.now(UTC) - timedelta(seconds=10),
            created_at=datetime.now(UTC),
        )
        db.add(d)
        db.commit()
        return d

    def test_successful_delivery(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()
        mock_response = MagicMock()
        mock_response.status_code = 200

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(return_value=mock_response)
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            count = deliver_pending_webhooks(db, fake_redis)

        assert count == 1
        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.DELIVERED
        assert d.delivered_at is not None
        assert d.attempt == 1

    def test_retry_on_server_error(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()
        mock_response = MagicMock()
        mock_response.status_code = 500

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(return_value=mock_response)
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.RETRY
        assert d.attempt == 1
        assert d.last_error == "HTTP 500"

    def test_fail_on_client_error(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()
        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(return_value=mock_response)
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.FAILED
        assert d.last_error == "HTTP 404"

    def test_retry_on_connection_error(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()
        import httpx as httpx_mod

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(side_effect=httpx_mod.ConnectError("Connection refused"))
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.RETRY
        assert d.attempt == 1

    def test_max_retries_exhausted(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        d = self._create_pending_delivery(db)
        # Set to last attempt
        d.attempt = 4
        d.status = WebhookStatus.RETRY
        db.commit()

        fake_redis = FakeRedis()
        mock_response = MagicMock()
        mock_response.status_code = 500

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(return_value=mock_response)
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.FAILED
        assert d.attempt == 5

    def test_six_hour_cutoff(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id)
        d = self._create_pending_delivery(db)
        # Set created_at to 7 hours ago
        d.created_at = datetime.now(UTC) - timedelta(hours=7)
        db.commit()

        fake_redis = FakeRedis()

        from services.webhook_service import deliver_pending_webhooks
        deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.FAILED
        assert d.last_error == "Exceeded maximum age"


# ═══════════════════════════════════════════════
# Rate limiting + circuit breaker tests
# ═══════════════════════════════════════════════

class TestWebhookRateLimitAndCircuit:

    def _create_pending_delivery(self, db, job_id=1):
        d = WebhookDelivery(
            job_id=job_id,
            execution_id="exec-wh-rl",
            webhook_url="https://hooks.example.com/webhook",
            payload='{"event":"execution.completed"}',
            status=WebhookStatus.PENDING,
            attempt=0,
            max_attempts=5,
            next_attempt_at=datetime.now(UTC) - timedelta(seconds=10),
            created_at=datetime.now(UTC),
        )
        db.add(d)
        db.commit()
        return d

    def test_rate_limited_delivery_skipped(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-wh-rl")
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()

        with patch("services.webhook_service.is_rate_limited", return_value=True):
            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        # Still PENDING — skipped due to rate limit
        assert d.status == WebhookStatus.PENDING
        assert d.attempt == 0

    def test_circuit_open_delivery_skipped(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-wh-rl")
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()

        from worker.circuit_breaker import CircuitOpenError
        with patch("services.webhook_service.is_rate_limited", return_value=False), \
             patch("services.webhook_service.CircuitBreaker") as mock_cb_cls:
            mock_cb_cls.return_value.check.side_effect = CircuitOpenError("hooks.example.com")

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.PENDING
        assert d.attempt == 0

    def test_429_response_treated_as_retryable(self, db_with_for_update):
        db = db_with_for_update
        job = _create_job(db)
        _create_execution(db, job_id=job.id, execution_id="exec-wh-rl")
        self._create_pending_delivery(db)

        fake_redis = FakeRedis()
        mock_response = MagicMock()
        mock_response.status_code = 429

        with patch("services.webhook_service.httpx.Client") as mock_client:
            mock_client.return_value.__enter__ = MagicMock(return_value=MagicMock(
                post=MagicMock(return_value=mock_response)
            ))
            mock_client.return_value.__exit__ = MagicMock(return_value=False)

            from services.webhook_service import deliver_pending_webhooks
            deliver_pending_webhooks(db, fake_redis)

        d = db.query(WebhookDelivery).first()
        assert d.status == WebhookStatus.RETRY
        assert d.last_error == "HTTP 429"


# ═══════════════════════════════════════════════
# Schema validation tests
# ═══════════════════════════════════════════════

class TestWebhookUrlValidation:

    def test_valid_webhook_urls(self):
        from schemas.job import JobCreate

        for url in [
            "https://hooks.slack.com/services/xxx",
            "http://example.com/webhook",
            "https://my-api.example.com:8443/hooks",
        ]:
            job = JobCreate(
                name="Test",
                task_type="string_manipulation",
                payload={"input": "hello"},
                webhook_url=url,
            )
            assert job.webhook_url == url

    def test_none_webhook_url_allowed(self):
        from schemas.job import JobCreate

        job = JobCreate(
            name="Test",
            task_type="string_manipulation",
            payload={"input": "hello"},
            webhook_url=None,
        )
        assert job.webhook_url is None

    def test_invalid_webhook_urls(self):
        from schemas.job import JobCreate

        invalid_urls = [
            "ftp://example.com/webhook",
            "http://127.0.0.1/hook",
            "http://10.0.0.1/hook",
            "http://192.168.1.1/hook",
            "http://172.16.0.1/hook",
            "http://localhost/hook",
            "http://[::1]/hook",
        ]
        for url in invalid_urls:
            with pytest.raises(Exception):  # noqa: B017, PT011
                JobCreate(
                    name="Test",
                    task_type="string_manipulation",
                    payload={"input": "hello"},
                    webhook_url=url,
                )


# ═══════════════════════════════════════════════
# Cleanup tests
# ═══════════════════════════════════════════════

class TestWebhookCleanup:

    def test_cleanup_old_deliveries(self, db_with_for_update):
        db = db_with_for_update
        _create_job(db)

        # Create an old delivered record
        old = WebhookDelivery(
            job_id=1,
            execution_id="exec-old",
            webhook_url="https://example.com/hook",
            payload="{}",
            status=WebhookStatus.DELIVERED,
            attempt=1,
            max_attempts=5,
            delivered_at=datetime.now(UTC) - timedelta(days=31),
            created_at=datetime.now(UTC) - timedelta(days=31),
        )
        db.add(old)

        # Create a recent delivered record
        recent = WebhookDelivery(
            job_id=1,
            execution_id="exec-recent",
            webhook_url="https://example.com/hook",
            payload="{}",
            status=WebhookStatus.DELIVERED,
            attempt=1,
            max_attempts=5,
            delivered_at=datetime.now(UTC) - timedelta(days=1),
            created_at=datetime.now(UTC) - timedelta(days=1),
        )
        db.add(recent)
        db.commit()

        from services.webhook_service import cleanup_old_deliveries
        count = cleanup_old_deliveries(db, retention_days=30)

        assert count == 1
        remaining = db.query(WebhookDelivery).all()
        assert len(remaining) == 1
        assert remaining[0].execution_id == "exec-recent"
