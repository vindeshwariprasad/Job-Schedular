"""Connection pool sizing and Prometheus instrumentation.

Why this exists
---------------
Every process (API workers, worker, scheduler) owns its own SQLAlchemy pool,
and Postgres has a hard ``max_connections`` limit (100 by default). Without
per-service sizing and metrics, the first sign of pool exhaustion is requests
hanging for ``pool_timeout`` seconds and then failing.

Design
------
* :class:`PoolSettings` - per-service defaults, overridable with env vars,
  validated at startup (fail fast on bad config).
* :func:`make_instrumented_pool` - builds a pool *subclass* per
  (service, pool) whose ``_do_get`` measures checkout wait time and counts
  checkout timeouts. Labels live on the class, so pools recreated by
  ``engine.dispose()`` keep them.
* Gauges are driven by pool events (connect/close/checkout/checkin) and kept
  in per-process counters. They use ``multiprocess_mode="livesum"`` so that
  under gunicorn the API's processes are summed, and dead processes drop out.
  (Scrape-time custom collectors would be simpler but do not work in
  Prometheus multiprocess mode.)
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

from logging_config import get_logger
from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy import event, exc
from sqlalchemy.pool import Pool, QueuePool

logger = get_logger("db.pool")

# ─── Metrics ──────────────────────────────────────────

_LABELS = ["service", "pool"]

db_pool_in_use = Gauge(
    "db_pool_in_use",
    "Connections currently checked out of the pool",
    _LABELS,
    multiprocess_mode="livesum",
)
db_pool_open = Gauge(
    "db_pool_open",
    "Connections currently open (idle + in use)",
    _LABELS,
    multiprocess_mode="livesum",
)
db_pool_overflow = Gauge(
    "db_pool_overflow",
    "Open connections beyond pool_size (overflow in use)",
    _LABELS,
    multiprocess_mode="livesum",
)
db_pool_capacity = Gauge(
    "db_pool_capacity",
    "Maximum connections this pool may open (pool_size + max_overflow); set once the pool is first used",
    _LABELS,
    multiprocess_mode="livesum",
)
db_pool_checkout_wait_seconds = Histogram(
    "db_pool_checkout_wait_seconds",
    "Time spent obtaining a connection from the pool (includes opening a new one)",
    _LABELS,
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
db_pool_checkout_timeouts_total = Counter(
    "db_pool_checkout_timeouts_total",
    "Checkouts that failed because the pool stayed exhausted for pool_timeout",
    _LABELS,
)
postgres_max_connections = Gauge(
    "postgres_max_connections",
    "Postgres max_connections setting, read once at process start",
    multiprocess_mode="max",
)

# ─── Settings ─────────────────────────────────────────


@dataclass(frozen=True)
class PoolSettings:
    pool_size: int
    max_overflow: int
    pool_timeout: float
    pool_recycle: int

    @property
    def capacity(self) -> int:
        return self.pool_size + self.max_overflow

    def engine_kwargs(self) -> dict:
        return {
            "pool_size": self.pool_size,
            "max_overflow": self.max_overflow,
            "pool_timeout": self.pool_timeout,
            "pool_recycle": self.pool_recycle,
        }


def default_pool_settings(service: str, max_workers: int) -> PoolSettings:
    """Per-service defaults sized to the process's real concurrency.

    * api       - async; one event loop multiplexes requests, so a small pool
                  suffices (x the number of gunicorn workers).
    * worker    - one connection per executor thread, plus headroom for the
                  heartbeat thread and the main loop.
    * scheduler - single-threaded leader loop.
    """
    if service == "worker":
        return PoolSettings(pool_size=max_workers + 2, max_overflow=5, pool_timeout=30, pool_recycle=300)
    if service == "scheduler":
        return PoolSettings(pool_size=2, max_overflow=2, pool_timeout=30, pool_recycle=300)
    return PoolSettings(pool_size=5, max_overflow=5, pool_timeout=30, pool_recycle=300)


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_float(name: str, default: float, minimum_exclusive: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if not value > minimum_exclusive:
        raise ValueError(f"{name} must be > {minimum_exclusive}, got {value}")
    return value


def pool_settings_from_env(service: str, max_workers: int) -> PoolSettings:
    """Defaults for *service*, overridden by DB_POOL_SIZE / DB_MAX_OVERFLOW /
    DB_POOL_TIMEOUT / DB_POOL_RECYCLE. Raises ValueError on invalid values."""
    d = default_pool_settings(service, max_workers)
    return PoolSettings(
        pool_size=_env_int("DB_POOL_SIZE", d.pool_size, minimum=1),
        max_overflow=_env_int("DB_MAX_OVERFLOW", d.max_overflow, minimum=0),
        pool_timeout=_env_float("DB_POOL_TIMEOUT", d.pool_timeout, minimum_exclusive=0),
        pool_recycle=_env_int("DB_POOL_RECYCLE", d.pool_recycle, minimum=-1),
    )


# ─── Instrumented pool ────────────────────────────────


class _PoolStats:
    """Per-process, per-(service, pool) connection counts. Thread-safe."""

    def __init__(self, service: str, pool_name: str, capacity: int) -> None:
        self.labels = {"service": service, "pool": pool_name}
        self.capacity = capacity
        self._lock = threading.Lock()
        self.open = 0
        self.in_use = 0
        self._capacity_reported = False

    def _publish(self, pool_size: int) -> None:
        db_pool_open.labels(**self.labels).set(self.open)
        db_pool_in_use.labels(**self.labels).set(self.in_use)
        db_pool_overflow.labels(**self.labels).set(max(0, self.open - pool_size))
        if not self._capacity_reported:
            # Only pools that actually connect count toward the budget; an
            # engine created but never used must not inflate capacity.
            db_pool_capacity.labels(**self.labels).set(self.capacity)
            self._capacity_reported = True

    def change(self, *, open_delta: int = 0, in_use_delta: int = 0, pool_size: int) -> None:
        with self._lock:
            self.open = max(0, self.open + open_delta)
            self.in_use = max(0, self.in_use + in_use_delta)
            self._publish(pool_size)


class _InstrumentedPoolMixin:
    """Times ``_do_get`` (the pool's "give me a connection" step)."""

    _stats: _PoolStats

    def _do_get(self):  # type: ignore[override]
        started = time.perf_counter()
        try:
            return super()._do_get()  # type: ignore[misc]
        except exc.TimeoutError:
            _safe(db_pool_checkout_timeouts_total.labels(**self._stats.labels).inc)
            logger.warning(
                "DB pool exhausted: no connection within pool_timeout",
                extra={**self._stats.labels, "capacity": self._stats.capacity},
            )
            raise
        finally:
            elapsed = time.perf_counter() - started
            _safe(lambda: db_pool_checkout_wait_seconds.labels(**self._stats.labels).observe(elapsed))


def _safe(fn) -> None:
    """Metrics must never break database access."""
    try:
        fn()
    except Exception:  # pragma: no cover - defensive
        logger.exception("Failed to record DB pool metric")


def make_instrumented_pool(
    base: type[QueuePool], service: str, pool_name: str, settings: PoolSettings,
) -> type[Pool]:
    """Return a subclass of *base* (QueuePool or AsyncAdaptedQueuePool) that
    records metrics under the given labels. Pass it as ``poolclass=``."""
    stats = _PoolStats(service, pool_name, settings.capacity)
    cls = type(
        f"Instrumented{base.__name__}_{service}_{pool_name}",
        (_InstrumentedPoolMixin, base),
        {
            "_stats": stats,
            # SQLAlchemy names the pool's logger after its class's module.
            # Keep it under "sqlalchemy.*" so routine pool INFO messages
            # (e.g. connection recycling) follow SQLAlchemy's logging config
            # instead of flowing into our application JSON logger.
            "__module__": base.__module__,
        },
    )

    def on(delta_open: int = 0, delta_in_use: int = 0):
        def listener(*_args) -> None:
            _safe(lambda: stats.change(
                open_delta=delta_open, in_use_delta=delta_in_use, pool_size=settings.pool_size,
            ))
        return listener

    # Class-level listeners apply to every instance, including pools that
    # engine.dispose() recreates (per-instance listeners would be copied
    # into the recreated pool and double-count). asyncio=False: SQLAlchemy
    # only supports that flag on instance-level dispatch, and it only
    # affects how connection arguments are adapted - ours ignore them.
    for name, kwargs in (
        ("connect", {"delta_open": 1}),
        ("close", {"delta_open": -1}),
        ("close_detached", {"delta_open": -1}),
        ("checkout", {"delta_in_use": 1}),
        ("checkin", {"delta_in_use": -1}),
    ):
        event.listen(cls, name, on(**kwargs), asyncio=False)
    return cls


def check_connection_budget(service: str, settings: PoolSettings, max_connections: int | None) -> None:
    """Record Postgres max_connections and warn if this process alone could exceed it."""
    if max_connections is None:
        return
    postgres_max_connections.set(max_connections)
    if settings.capacity > max_connections:
        logger.warning(
            "DB pool capacity %d for service=%s exceeds Postgres max_connections=%d",
            settings.capacity, service, max_connections,
        )
