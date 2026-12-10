"""Retention job: old history is deleted, everything still needed is kept.

Runs against SQLite always, and against real PostgreSQL too when
INTEGRATION_DATABASE_URL is set (same assertions, real SQL planner/types).
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from db.models.job import Job
from db.models.user import User
from prometheus_client import REGISTRY
from scheduler import retention

from tests.conftest_integration import INTEGRATION_DB_URL

BACKENDS = ["db", pytest.param("pg_db", marks=pytest.mark.integration)]
if not INTEGRATION_DB_URL:
    BACKENDS = ["db"]

NOW = datetime.now(UTC)


def days_ago(n: float) -> datetime:
    return NOW - timedelta(days=n)


@pytest.fixture(params=BACKENDS)
def session(request):
    return request.getfixturevalue(request.param)


@pytest.fixture
def job(session):
    user = User(username=f"ret-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@ret.test", hashed_password="x")
    session.add(user)
    session.commit()
    j = Job(user_id=user.id, name="r", task_type="math", payload={"expression": "1+1"}, rate_limit_per_min=60)
    session.add(j)
    session.commit()
    return j


def make_exec(session, job, status=ExecutionStatus.SUCCESS, age_days=40.0, events=2):
    when = days_ago(age_days)
    ex = Execution(
        job_id=job.id, execution_id=str(uuid.uuid4()), status=status, attempt=1,
        created_at=when, started_at=when, finished_at=when if status in retention._TERMINAL else None,
    )
    session.add(ex)
    for _ in range(events):
        session.add(ExecutionEvent(execution_id=ex.execution_id, event_type="CREATED"))
    session.commit()
    # Plain values: the ORM object can't be read after its row is deleted.
    return SimpleNamespace(id=ex.id, execution_id=ex.execution_id)


def exists(session, ex) -> bool:
    return session.query(Execution).filter(Execution.id == ex.id).count() == 1


def event_count(session, ex) -> int:
    return session.query(ExecutionEvent).filter(ExecutionEvent.execution_id == ex.execution_id).count()


class TestExecutions:
    def test_old_finished_executions_and_their_events_are_deleted(self, session, job):
        old_ok = make_exec(session, job, ExecutionStatus.SUCCESS, age_days=45)
        old_failed = make_exec(session, job, ExecutionStatus.FAILED, age_days=40)
        latest = make_exec(session, job, ExecutionStatus.SUCCESS, age_days=35)

        assert retention.purge_executions(session, days=30) == 2

        assert not exists(session, old_ok) and event_count(session, old_ok) == 0
        assert not exists(session, old_failed) and event_count(session, old_failed) == 0
        assert exists(session, latest) and event_count(session, latest) == 2

    def test_recent_executions_are_kept(self, session, job):
        recent = [make_exec(session, job, age_days=d) for d in (20, 10, 1)]
        assert retention.purge_executions(session, days=30) == 0
        assert all(exists(session, e) for e in recent)

    def test_latest_finished_execution_per_job_is_kept(self, session, job):
        """Dependencies read the parent's latest finished run; deleting it would block children forever."""
        only = make_exec(session, job, ExecutionStatus.SUCCESS, age_days=400)
        assert retention.purge_executions(session, days=30) == 0
        assert exists(session, only)

    def test_unfinished_executions_are_never_deleted(self, session, job):
        stuck = [make_exec(session, job, s, age_days=100) for s in
                 (ExecutionStatus.PENDING, ExecutionStatus.RUNNING, ExecutionStatus.BLOCKED)]
        make_exec(session, job, ExecutionStatus.SUCCESS, age_days=1)
        retention.purge_executions(session, days=30)
        assert all(exists(session, e) for e in stuck)

    def test_executions_referenced_by_the_dlq_are_kept(self, session, job):
        in_dlq = make_exec(session, job, ExecutionStatus.FAILED, age_days=60)
        make_exec(session, job, ExecutionStatus.SUCCESS, age_days=1)
        session.add(DeadLetterJob(job_id=job.id, execution_id=in_dlq.execution_id, payload={}, error="x",
                                  failed_at=days_ago(60)))
        session.commit()

        assert retention.purge_executions(session, days=30) == 0
        assert exists(session, in_dlq)

    def test_other_jobs_history_is_independent(self, session, job):
        other = Job(user_id=job.user_id, name="o", task_type="math", payload={}, rate_limit_per_min=60)
        session.add(other)
        session.commit()
        other_only = make_exec(session, other, age_days=90)  # latest for `other`
        make_exec(session, job, age_days=90)
        make_exec(session, job, age_days=1)

        assert retention.purge_executions(session, days=30) == 1
        assert exists(session, other_only)

    def test_batches_until_done(self, session, job):
        for d in range(40, 47):
            make_exec(session, job, age_days=d, events=1)
        latest = make_exec(session, job, age_days=1)
        assert retention.purge_executions(session, days=30, batch_size=2) == 7
        assert session.query(Execution).count() == 1 and exists(session, latest)

    def test_one_run_is_bounded(self, session, job):
        for d in range(40, 47):
            make_exec(session, job, age_days=d, events=0)
        make_exec(session, job, age_days=1)
        assert retention.purge_executions(session, days=30, batch_size=2, max_batches=2) == 4
        assert retention.purge_executions(session, days=30, batch_size=2, max_batches=2) == 3  # rest next run

    def test_zero_disables(self, session, job):
        old = make_exec(session, job, age_days=500)
        make_exec(session, job, age_days=1)
        assert retention.purge_executions(session, days=0) == 0
        assert exists(session, old)


class TestDeadLetters:
    def _dlq(self, session, job, age_days):
        row = DeadLetterJob(job_id=job.id, execution_id=str(uuid.uuid4()), payload={}, error="x",
                            failed_at=days_ago(age_days))
        session.add(row)
        session.commit()
        return SimpleNamespace(id=row.id)

    def test_old_entries_deleted_recent_kept(self, session, job):
        old = self._dlq(session, job, 100)
        recent = self._dlq(session, job, 10)
        assert retention.purge_dead_letters(session, days=90) == 1
        ids = {r.id for r in session.query(DeadLetterJob).all()}
        assert old.id not in ids and recent.id in ids

    def test_zero_disables(self, session, job):
        self._dlq(session, job, 1000)
        assert retention.purge_dead_letters(session, days=0) == 0

    def test_expired_dlq_entry_releases_its_execution_in_the_same_run(self, session, job):
        ex = make_exec(session, job, ExecutionStatus.FAILED, age_days=120)
        make_exec(session, job, ExecutionStatus.SUCCESS, age_days=1)
        session.add(DeadLetterJob(job_id=job.id, execution_id=ex.execution_id, payload={}, error="x",
                                  failed_at=days_ago(120)))
        session.commit()

        result = retention.run_retention(session, execution_days=30, dlq_days=90)

        assert result == {"dead_letter_jobs": 1, "executions": 1}
        assert not exists(session, ex)


def test_deletions_are_counted(db, job):
    before = REGISTRY.get_sample_value("retention_deleted_total", {"table": "executions"}) or 0.0
    make_exec(db, job, age_days=50)
    make_exec(db, job, age_days=1)
    retention.purge_executions(db, days=30)
    assert REGISTRY.get_sample_value("retention_deleted_total", {"table": "executions"}) == before + 1
    assert (REGISTRY.get_sample_value("retention_deleted_total", {"table": "execution_events"}) or 0) >= 2


class TestRunnerIntegration:
    """The leader runs retention on its interval, and a failure never breaks the cycle."""

    def _run_leader(self, monkeypatch, retention_fn, cycles=2):
        from scheduler import runner

        monkeypatch.setattr(runner, "SHUTDOWN", False)
        monkeypatch.setattr(runner, "RETENTION_INTERVAL", 0)
        monkeypatch.setattr(runner, "run_retention", retention_fn)
        monkeypatch.setattr(runner, "_try_acquire_lock", lambda r: True)
        monkeypatch.setattr(runner, "_renew_lock", lambda r: True)
        monkeypatch.setattr(runner, "_release_lock", lambda r: None)
        monkeypatch.setattr(runner, "is_feature_enabled", lambda name, r: False)
        monkeypatch.setattr(runner, "SessionLocal", lambda: MagicMock())
        monkeypatch.setattr(runner, "seconds_until_next_due", lambda r: None)
        monkeypatch.setattr(runner, "promote_due", lambda r: 0)
        monkeypatch.setattr(runner, "recover_stale_running", lambda db, r: None)
        monkeypatch.setattr(runner, "recover_orphaned_executions", lambda db: None)
        monkeypatch.setattr(runner, "sweep_blocked_executions", lambda db, r: None)
        scheduled = []
        monkeypatch.setattr(runner, "run_scheduler_once", lambda db: scheduled.append(1) or 0)
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) >= cycles:
                runner.SHUTDOWN = True

        monkeypatch.setattr(runner.time, "sleep", fake_sleep)
        monkeypatch.setattr(runner, "validate_heartbeat_config", lambda: None, raising=False)
        runner.start_scheduler(redis=MagicMock())
        return scheduled, sleeps

    def test_runs_on_the_leader(self, monkeypatch):
        calls = []
        self._run_leader(monkeypatch, lambda db: calls.append(db))
        assert len(calls) == 2

    def test_failure_is_isolated(self, monkeypatch):
        before = REGISTRY.get_sample_value("scheduler_loop_errors_total", {"stage": "retention"}) or 0.0

        def boom(db):
            raise RuntimeError("disk full")

        scheduled, sleeps = self._run_leader(monkeypatch, boom)
        assert len(scheduled) == 2  # scheduling continued
        assert all(s <= 10.0 for s in sleeps)  # normal (not error) sleep path
        after = REGISTRY.get_sample_value("scheduler_loop_errors_total", {"stage": "retention"})
        assert after == before + 2
