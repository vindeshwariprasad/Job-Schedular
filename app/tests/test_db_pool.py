"""Tests for db.pool: pool sizing config and Prometheus pool instrumentation.

Uses real SQLAlchemy pools over SQLite files, so event wiring is exercised
against the actual library rather than mocks.
"""

import asyncio
import logging
import threading
import uuid

import pytest
from db.pool import (
    PoolSettings,
    check_connection_budget,
    default_pool_settings,
    make_instrumented_pool,
    pool_settings_from_env,
)
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, exc, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool

ENV_VARS = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT", "DB_POOL_RECYCLE")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def metric(name: str, service: str, pool: str = "sync") -> float | None:
    return REGISTRY.get_sample_value(name, {"service": service, "pool": pool})


def make_engine(tmp_path, settings: PoolSettings, service: str | None = None):
    service = service or f"t-{uuid.uuid4().hex[:8]}"
    poolclass = make_instrumented_pool(QueuePool, service, "sync", settings)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pool.db'}",
        poolclass=poolclass,
        connect_args={"check_same_thread": False},
        **settings.engine_kwargs(),
    )
    return engine, service


SMALL = PoolSettings(pool_size=1, max_overflow=1, pool_timeout=0.2, pool_recycle=300)


# ─── Settings ─────────────────────────────────────────


class TestPoolSettings:
    def test_service_defaults(self):
        assert default_pool_settings("api", 10).engine_kwargs() == {
            "pool_size": 5, "max_overflow": 5, "pool_timeout": 30, "pool_recycle": 300,
        }
        assert default_pool_settings("scheduler", 10).capacity == 4

    def test_worker_pool_tracks_thread_count(self):
        # one connection per executor thread + heartbeat + main loop
        assert default_pool_settings("worker", 10).pool_size == 12
        assert default_pool_settings("worker", 25).pool_size == 27

    def test_unknown_service_gets_api_defaults(self):
        assert default_pool_settings("seed-script", 10) == default_pool_settings("api", 10)

    def test_default_budget_fits_postgres_default(self):
        api = default_pool_settings("api", 10).capacity * 2  # 2 gunicorn workers
        worker = default_pool_settings("worker", 10).capacity
        scheduler = default_pool_settings("scheduler", 10).capacity
        assert api + worker + scheduler == 41
        assert api + worker + scheduler < 100 * 0.5

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("DB_POOL_SIZE", "7")
        monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
        monkeypatch.setenv("DB_POOL_TIMEOUT", "2.5")
        monkeypatch.setenv("DB_POOL_RECYCLE", "-1")
        s = pool_settings_from_env("api", 10)
        assert (s.pool_size, s.max_overflow, s.pool_timeout, s.pool_recycle) == (7, 0, 2.5, -1)

    def test_blank_env_uses_default(self, monkeypatch):
        monkeypatch.setenv("DB_POOL_SIZE", "  ")
        assert pool_settings_from_env("scheduler", 10).pool_size == 2

    @pytest.mark.parametrize(
        ("name", "value", "fragment"),
        [
            ("DB_POOL_SIZE", "abc", "must be an integer"),
            ("DB_POOL_SIZE", "0", "must be >= 1"),
            ("DB_MAX_OVERFLOW", "-1", "must be >= 0"),
            ("DB_POOL_TIMEOUT", "0", "must be > 0"),
            ("DB_POOL_TIMEOUT", "soon", "must be a number"),
            ("DB_POOL_RECYCLE", "-2", "must be >= -1"),
        ],
    )
    def test_invalid_env_fails_fast(self, monkeypatch, name, value, fragment):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=fragment):
            pool_settings_from_env("api", 10)


# ─── Instrumentation ──────────────────────────────────


class TestInstrumentedPool:
    def test_capacity_not_reported_until_first_connection(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        assert metric("db_pool_capacity", svc) is None
        with engine.connect() as conn:
            conn.execute(text("select 1"))
        assert metric("db_pool_capacity", svc) == 2
        engine.dispose()

    def test_checkout_and_checkin_tracked(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        conn = engine.connect()
        assert metric("db_pool_in_use", svc) == 1
        assert metric("db_pool_open", svc) == 1
        conn.close()
        assert metric("db_pool_in_use", svc) == 0
        assert metric("db_pool_open", svc) == 1  # stays idle in the pool
        engine.dispose()

    def test_overflow_tracked(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        c1, c2 = engine.connect(), engine.connect()
        assert metric("db_pool_in_use", svc) == 2
        assert metric("db_pool_overflow", svc) == 1
        # QueuePool keeps a returned connection idle while its queue has room,
        # so two connections are still open (one beyond pool_size).
        c2.close()
        assert metric("db_pool_open", svc) == 2
        assert metric("db_pool_overflow", svc) == 1
        # Queue now full: the next returned connection is closed.
        c1.close()
        assert metric("db_pool_open", svc) == 1
        assert metric("db_pool_overflow", svc) == 0
        engine.dispose()

    def test_wait_time_observed(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        before = metric("db_pool_checkout_wait_seconds_count", svc) or 0
        for _ in range(3):
            with engine.connect():
                pass
        assert metric("db_pool_checkout_wait_seconds_count", svc) == before + 3
        engine.dispose()

    def test_timeout_counted_and_reraised(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        held = [engine.connect(), engine.connect()]  # capacity 2 exhausted
        with pytest.raises(exc.TimeoutError):
            engine.connect()
        assert metric("db_pool_checkout_timeouts_total", svc) == 1
        # the failed attempt still waited ~pool_timeout and was observed
        assert metric("db_pool_checkout_wait_seconds_sum", svc) >= SMALL.pool_timeout * 0.9
        assert metric("db_pool_in_use", svc) == 2
        for c in held:
            c.close()
        engine.dispose()

    def test_invalidated_connection_is_released(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        conn = engine.connect()
        conn.invalidate()
        assert metric("db_pool_in_use", svc) == 0
        assert metric("db_pool_open", svc) == 0
        conn.close()
        assert metric("db_pool_in_use", svc) == 0  # no double decrement
        engine.dispose()

    def test_dispose_closes_idle_and_recreated_pool_keeps_labels(self, tmp_path):
        engine, svc = make_engine(tmp_path, SMALL)
        with engine.connect():
            pass
        assert metric("db_pool_open", svc) == 1
        engine.dispose()
        assert metric("db_pool_open", svc) == 0
        with engine.connect():  # new pool instance from recreate()
            assert metric("db_pool_in_use", svc) == 1
        engine.dispose()

    def test_concurrent_use_returns_to_zero(self, tmp_path):
        settings = PoolSettings(pool_size=3, max_overflow=2, pool_timeout=10, pool_recycle=300)
        engine, svc = make_engine(tmp_path, settings)
        peak = []
        errors = []

        def work():
            try:
                for _ in range(20):
                    with engine.connect() as conn:
                        conn.execute(text("select 1"))
                        peak.append(metric("db_pool_in_use", svc))
            except Exception as e:  # pragma: no cover - surfaced below
                errors.append(e)

        threads = [threading.Thread(target=work) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert metric("db_pool_in_use", svc) == 0
        assert max(peak) <= settings.capacity
        assert metric("db_pool_open", svc) <= settings.capacity
        engine.dispose()

    def test_async_pool_instrumented(self, tmp_path):
        svc = f"t-{uuid.uuid4().hex[:8]}"
        poolclass = make_instrumented_pool(AsyncAdaptedQueuePool, svc, "async", SMALL)
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'a.db'}", poolclass=poolclass, **SMALL.engine_kwargs(),
        )

        async def run():
            async with engine.connect() as conn:
                await conn.execute(text("select 1"))
                assert metric("db_pool_in_use", svc, "async") == 1
            assert metric("db_pool_in_use", svc, "async") == 0
            assert metric("db_pool_capacity", svc, "async") == 2
            await engine.dispose()

        asyncio.run(run())

    def test_pool_logs_stay_under_sqlalchemy_logger(self, tmp_path):
        # Otherwise SQLAlchemy's INFO messages (recycling, etc.) would be
        # emitted by our "db.pool" JSON logger.
        engine, _ = make_engine(tmp_path, SMALL)
        assert engine.pool.logger.name.startswith("sqlalchemy.pool")
        engine.dispose()

    def test_pools_are_isolated_by_label(self, tmp_path):
        e1, s1 = make_engine(tmp_path, SMALL)
        e2, s2 = make_engine(tmp_path, SMALL)
        c = e1.connect()
        assert metric("db_pool_in_use", s1) == 1
        assert metric("db_pool_in_use", s2) in (None, 0)
        c.close()
        e1.dispose()
        e2.dispose()


# ─── Budget check ─────────────────────────────────────


class TestConnectionBudget:
    def test_records_max_connections(self):
        check_connection_budget("api", SMALL, 123)
        assert REGISTRY.get_sample_value("postgres_max_connections") == 123

    # The project's loggers don't propagate (they own a JSON stdout handler),
    # so caplog can't see them; attach a recording handler directly.
    @pytest.fixture
    def pool_log(self):
        records: list[logging.LogRecord] = []

        class Recorder(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Recorder(level=logging.WARNING)
        log = logging.getLogger("db.pool")
        log.addHandler(handler)
        yield records
        log.removeHandler(handler)

    def test_warns_when_single_process_exceeds_limit(self, pool_log):
        big = PoolSettings(pool_size=80, max_overflow=40, pool_timeout=30, pool_recycle=300)
        check_connection_budget("worker", big, 100)
        assert any("exceeds Postgres max_connections=100" in r.getMessage() for r in pool_log)

    def test_no_warning_within_limit(self, pool_log):
        check_connection_budget("api", SMALL, 100)
        assert pool_log == []

    def test_unknown_limit_is_noop(self):
        check_connection_budget("api", SMALL, None)  # must not raise


class TestStartupBudgetRecording:
    """db.session reads SHOW max_connections once per process at startup."""

    def test_sync_success(self, monkeypatch):
        from unittest.mock import MagicMock

        import db.session as session

        conn = MagicMock()
        conn.execute.return_value.scalar.return_value = "250"
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = conn
        monkeypatch.setattr(session, "sync_engine", engine)

        session.record_connection_budget_sync()

        assert REGISTRY.get_sample_value("postgres_max_connections") == 250

    def test_sync_failure_is_logged_not_raised(self, monkeypatch):
        from unittest.mock import MagicMock

        import db.session as session

        engine = MagicMock()
        engine.connect.side_effect = OSError("db down")
        monkeypatch.setattr(session, "sync_engine", engine)

        session.record_connection_budget_sync()  # worker must still start

    def test_async_success_and_failure(self, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        import db.session as session

        result = MagicMock()
        result.scalar.return_value = 180
        conn = MagicMock()
        conn.execute = AsyncMock(return_value=result)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=conn)
        cm.__aexit__ = AsyncMock(return_value=False)
        engine = MagicMock()
        engine.connect.return_value = cm
        monkeypatch.setattr(session, "async_engine", engine)

        asyncio.run(session.record_connection_budget_async())
        assert REGISTRY.get_sample_value("postgres_max_connections") == 180

        engine.connect.side_effect = OSError("db down")
        asyncio.run(session.record_connection_budget_async())  # API must still start
