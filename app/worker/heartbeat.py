"""Worker heartbeat: proof of life for the jobs a worker is running.

While a job executes, its row's ``heartbeat_at`` is refreshed every
HEARTBEAT_INTERVAL seconds. The scheduler's watchdog treats a RUNNING job
whose heartbeat is older than HEARTBEAT_TIMEOUT as orphaned (its worker
crashed, was OOM-killed, or lost the database) and recovers it.

Design choices:

* One batched UPDATE per worker per interval, not one per job, so database
  load grows with the number of workers, not the number of running jobs.
* ``heartbeat_at = now()`` uses the DATABASE clock. The watchdog compares
  against the same clock, so clock skew between hosts can't make a healthy
  job look dead (or a dead one look alive).
* The UPDATE only touches rows still RUNNING *and* owned by this worker
  (``worker_id``), so a worker can never keep alive a job that was already
  recovered and handed to someone else.
* Failures are logged and counted, never raised: a missed heartbeat is
  tolerated (the timeout covers at least two intervals); crashing the worker
  over it would be worse.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from db.models.execution import Execution, ExecutionStatus
from logging_config import get_logger
from metrics.prometheus import worker_heartbeat_active, worker_heartbeat_failures_total
from sqlalchemy import func, update
from sqlalchemy.orm import Session

logger = get_logger("worker.heartbeat")


class HeartbeatManager:
    def __init__(
        self,
        worker_id: str,
        interval: float,
        session_factory: Callable[[], Session],
    ) -> None:
        self.worker_id = worker_id
        self.interval = interval
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ─── Registration (called from job threads) ───

    def register(self, execution_id: str) -> None:
        with self._lock:
            self._active.add(execution_id)
            worker_heartbeat_active.set(len(self._active))

    def unregister(self, execution_id: str) -> None:
        with self._lock:
            self._active.discard(execution_id)
            worker_heartbeat_active.set(len(self._active))

    def active(self) -> list[str]:
        with self._lock:
            return sorted(self._active)

    # ─── Beating ───

    def beat_once(self) -> int:
        """Refresh heartbeat_at for every registered job. Returns rows updated."""
        ids = self.active()
        if not ids:
            return 0
        try:
            with self._session_factory() as db:
                result = db.execute(
                    update(Execution)
                    .where(
                        Execution.execution_id.in_(ids),
                        Execution.worker_id == self.worker_id,
                        Execution.status == ExecutionStatus.RUNNING,
                    )
                    .values(heartbeat_at=func.now())
                    .execution_options(synchronize_session=False)
                )
                db.commit()
                updated = result.rowcount or 0
        except Exception as e:
            worker_heartbeat_failures_total.inc()
            logger.error("Heartbeat write failed for %d job(s): %s", len(ids), e)
            return 0
        if updated < len(ids):
            # Normal briefly at job end; persistent mismatch means the
            # watchdog recovered a job this worker still thinks it owns.
            logger.debug("Heartbeat matched %d of %d registered job(s)", updated, len(ids))
        return updated

    # ─── Background thread ───

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="heartbeat", daemon=True)
        self._thread.start()
        logger.info("Heartbeat started: worker_id=%s interval=%ss", self.worker_id, self.interval)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        # Event.wait doubles as an interruptible sleep: stop() wakes it at once.
        while not self._stop.wait(self.interval):
            self.beat_once()
