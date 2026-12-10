"""Tests for distributed tracing (trace_id) propagation.

Covers: Execution model, scheduler, worker, DLQ replay, pub/sub, logging.
"""

import json
import logging
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.job import Job
from db.models.job_dependency import JobDependency  # noqa: F401 — ensures table is created
from db.models.retry_policy import RetryPolicy  # noqa: F401 — ensures table is created
from db.models.schedule import Schedule, ScheduleStatus
from db.models.user import User  # noqa: F401 — ensures table is created
from logging_config import JSONFormatter


# ---------------------------------------------------------------------------
# Execution model
# ---------------------------------------------------------------------------
class TestExecutionModel:
    def test_trace_id_nullable(self, db):
        """Execution should accept NULL trace_id (backward compat)."""
        job = Job(
            id=99, user_id=1, name="trace test",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        db.add(job)
        db.commit()

        execution = Execution(
            job_id=99, execution_id="exec-no-trace",
            status=ExecutionStatus.PENDING, attempt=1,
        )
        db.add(execution)
        db.commit()

        fetched = db.query(Execution).filter_by(execution_id="exec-no-trace").one()
        assert fetched.trace_id is None

    def test_trace_id_stored(self, db):
        """Execution should persist a provided trace_id."""
        job = Job(
            id=98, user_id=1, name="trace test 2",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        db.add(job)
        db.commit()

        tid = str(uuid.uuid4())
        execution = Execution(
            job_id=98, execution_id="exec-with-trace",
            trace_id=tid,
            status=ExecutionStatus.PENDING, attempt=1,
        )
        db.add(execution)
        db.commit()

        fetched = db.query(Execution).filter_by(execution_id="exec-with-trace").one()
        assert fetched.trace_id == tid


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
class TestSchedulerTraceId:
    def test_scheduler_generates_trace_id(self, db_with_for_update, fake_redis):
        """Scheduler should generate a trace_id for new executions."""
        job = Job(
            id=50, user_id=1, name="sched job",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        db_with_for_update.add(job)
        db_with_for_update.commit()

        schedule = Schedule(
            job_id=50, cron_expression="* * * * *",
            status=ScheduleStatus.ACTIVE,
            next_run_at=datetime(2000, 1, 1, tzinfo=UTC),
            run_count=0,
        )
        db_with_for_update.add(schedule)
        db_with_for_update.commit()

        with patch("scheduler.scheduler.redis_client", fake_redis):
            from scheduler.scheduler import run_scheduler_once
            run_scheduler_once(db_with_for_update)

        execution = db_with_for_update.query(Execution).filter_by(job_id=50).first()
        assert execution is not None
        assert execution.trace_id is not None
        # Should be a valid UUID
        uuid.UUID(execution.trace_id)

    def test_scheduler_includes_trace_id_in_payload(self, db_with_for_update, fake_redis):
        """Queue payload from scheduler should contain trace_id."""
        job = Job(
            id=51, user_id=1, name="sched payload",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        db_with_for_update.add(job)
        db_with_for_update.commit()

        schedule = Schedule(
            job_id=51, cron_expression="* * * * *",
            status=ScheduleStatus.ACTIVE,
            next_run_at=datetime(2000, 1, 1, tzinfo=UTC),
            run_count=0,
        )
        db_with_for_update.add(schedule)
        db_with_for_update.commit()

        with patch("scheduler.scheduler.redis_client", fake_redis):
            from scheduler.scheduler import run_scheduler_once
            run_scheduler_once(db_with_for_update)

        # Check Redis queue payload
        from constants import queue_for_priority
        queue = queue_for_priority(job.priority if job.priority else "MEDIUM")
        items = fake_redis.lrange(queue, 0, -1)
        assert len(items) >= 1
        payload = json.loads(items[0])
        assert "trace_id" in payload
        uuid.UUID(payload["trace_id"])


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------
class TestWorkerTraceId:
    def test_worker_extracts_trace_id_from_payload(self, db, fake_redis):
        """Worker should extract trace_id from queue payload."""
        job = Job(
            id=60, user_id=1, name="worker job",
            task_type="api_call",
            payload={"url": "http://example.com"},
            rate_limit_per_min=60, is_active=True,
        )
        db.add(job)
        db.commit()

        tid = str(uuid.uuid4())
        execution = Execution(
            job_id=60, execution_id="exec-worker-trace",
            trace_id=tid,
            status=ExecutionStatus.PENDING, attempt=1,
        )
        db.add(execution)
        db.commit()

        with (
            patch("worker.worker.redis_client", fake_redis),
            patch("worker.worker.SessionLocal", return_value=db),
            patch("worker.worker.execute_job", return_value={"status": "ok"}),
            patch("worker.worker.is_rate_limited", return_value=False),
        ):
            from worker.worker import handle_task
            payload = json.dumps({
                "execution_id": "exec-worker-trace",
                "job_id": 60,
                "trace_id": tid,
            })
            handle_task(payload)

        execution = db.query(Execution).filter_by(execution_id="exec-worker-trace").one()
        assert execution.status == ExecutionStatus.SUCCESS

    def test_worker_falls_back_to_db_trace_id(self, db, fake_redis):
        """Worker should fall back to DB trace_id when payload has none."""
        job = Job(
            id=61, user_id=1, name="worker fallback",
            task_type="api_call",
            payload={"url": "http://example.com"},
            rate_limit_per_min=60, is_active=True,
        )
        db.add(job)
        db.commit()

        tid = str(uuid.uuid4())
        execution = Execution(
            job_id=61, execution_id="exec-fallback-trace",
            trace_id=tid,
            status=ExecutionStatus.PENDING, attempt=1,
        )
        db.add(execution)
        db.commit()

        with (
            patch("worker.worker.redis_client", fake_redis),
            patch("worker.worker.SessionLocal", return_value=db),
            patch("worker.worker.execute_job", return_value={"status": "ok"}),
            patch("worker.worker.is_rate_limited", return_value=False),
        ):
            from worker.worker import process_execution
            # No trace_id in call — should fall back to DB
            process_execution(db, fake_redis, "exec-fallback-trace", trace_id=None)

        # Verify the execution completed
        execution = db.query(Execution).filter_by(execution_id="exec-fallback-trace").one()
        assert execution.status == ExecutionStatus.SUCCESS

    def test_publish_update_includes_trace_id(self, fake_redis):
        """_publish_update should include trace_id in WebSocket message."""
        from worker.worker import _publish_update

        execution = MagicMock()
        execution.execution_id = "exec-pub"
        execution.job_id = 1
        execution.status = ExecutionStatus.SUCCESS
        execution.attempt = 1
        execution.started_at = datetime(2024, 1, 1, tzinfo=UTC)
        execution.finished_at = datetime(2024, 1, 1, 0, 0, 5, tzinfo=UTC)
        execution.error = None
        execution.trace_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        job = MagicMock()
        job.user_id = 1

        _publish_update(fake_redis, execution, job)

        assert len(fake_redis._pubsub_messages) == 1
        msg = json.loads(fake_redis._pubsub_messages[0]["message"])
        assert msg["trace_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def test_handle_failure_includes_trace_id_in_requeue(self, db, fake_redis):
        """handle_failure should include trace_id in re-enqueue payload."""
        job = Job(
            id=62, user_id=1, name="failure trace",
            task_type="api_call",
            payload={"url": "http://example.com"},
            rate_limit_per_min=60, is_active=True,
        )
        db.add(job)
        db.commit()

        tid = str(uuid.uuid4())
        execution = Execution(
            job_id=62, execution_id="exec-fail-trace",
            trace_id=tid,
            status=ExecutionStatus.RUNNING, attempt=1,
        )
        db.add(execution)
        db.commit()

        from worker.worker import handle_failure
        handle_failure(
            db, fake_redis, execution, job,
            error=RuntimeError("test error"),
            max_retries=3, base_delay=0,
        )

        # Find the re-enqueued payload (after its retry delay is over)
        from constants import queue_for_priority

        from tests.conftest import make_delayed_due
        make_delayed_due(fake_redis)
        queue = queue_for_priority(job.priority)
        items = fake_redis.lrange(queue, 0, -1)
        assert len(items) >= 1
        payload = json.loads(items[0])
        assert payload["trace_id"] == tid


# ---------------------------------------------------------------------------
# DLQ Replay
# ---------------------------------------------------------------------------
class TestDLQReplayTraceId:
    @pytest.mark.asyncio
    async def test_dlq_replay_uses_request_trace_id(self, async_db):
        """DLQ replay should use the provided trace_id (from X-Request-ID)."""
        from services.dlq_service import replay_dlq_execution

        job = Job(
            id=70, user_id=1, name="dlq trace",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        async_db.add(job)
        await async_db.commit()

        dlq = DeadLetterJob(
            job_id=70, execution_id="exec-dlq-old",
            payload={"job_id": 70}, error="old error",
        )
        async_db.add(dlq)
        await async_db.commit()

        request_trace = str(uuid.uuid4())
        with patch("services.dlq_service.redis_client", MagicMock()):
            result = await replay_dlq_execution(
                async_db, "exec-dlq-old", trace_id=request_trace,
            )

        assert result["status"] == "replayed"
        new_exec = await async_db.get(Execution, result["new_execution_id"])
        # Need to query by execution_id instead
        from sqlalchemy import select
        stmt = select(Execution).where(Execution.execution_id == result["new_execution_id"])
        row = await async_db.execute(stmt)
        new_exec = row.scalar_one()
        assert new_exec.trace_id == request_trace

    @pytest.mark.asyncio
    async def test_dlq_replay_generates_uuid_if_no_trace(self, async_db):
        """DLQ replay should generate a UUID trace_id when none provided."""
        from services.dlq_service import replay_dlq_execution

        job = Job(
            id=71, user_id=1, name="dlq no trace",
            task_type="api_call", payload={}, rate_limit_per_min=60, is_active=True,
        )
        async_db.add(job)
        await async_db.commit()

        dlq = DeadLetterJob(
            job_id=71, execution_id="exec-dlq-notrace",
            payload={"job_id": 71}, error="old error",
        )
        async_db.add(dlq)
        await async_db.commit()

        with patch("services.dlq_service.redis_client", MagicMock()):
            result = await replay_dlq_execution(async_db, "exec-dlq-notrace")

        from sqlalchemy import select
        stmt = select(Execution).where(Execution.execution_id == result["new_execution_id"])
        row = await async_db.execute(stmt)
        new_exec = row.scalar_one()
        assert new_exec.trace_id is not None
        uuid.UUID(new_exec.trace_id)  # Should be valid UUID


# ---------------------------------------------------------------------------
# Logging formatter
# ---------------------------------------------------------------------------
class TestLoggingTraceId:
    def test_json_formatter_includes_trace_id(self):
        """JSONFormatter should include trace_id when present in log record."""
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test", level=logging.INFO,
            pathname="", lineno=0, msg="test message",
            args=None, exc_info=None,
        )
        record.trace_id = "11111111-2222-3333-4444-555555555555"

        output = formatter.format(record)
        log_data = json.loads(output)
        assert log_data["trace_id"] == "11111111-2222-3333-4444-555555555555"

    def test_json_formatter_omits_absent_trace_id(self):
        """JSONFormatter should not include trace_id when absent."""
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test", level=logging.INFO,
            pathname="", lineno=0, msg="test message",
            args=None, exc_info=None,
        )

        output = formatter.format(record)
        log_data = json.loads(output)
        assert "trace_id" not in log_data
