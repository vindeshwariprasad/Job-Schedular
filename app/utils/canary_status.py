"""Canary pipeline status, shared through Redis.

The scheduler leader injects a canary job every CANARY_INTERVAL_SECONDS and
records ``last_injected_at``; the worker records ``last_success_at`` (and
``consecutive_failures``) when it processes one. Both live in one Redis hash,
so any process (here: the API's /health) can judge the pipeline. A gauge
can't do this: it lives in the memory of the process that sets it.

Statuses:
  healthy   a canary completed within STALE_AFTER
  pending   injected recently, not processed yet
  stale     injected over STALE_AFTER ago and never processed (workers down,
            queue stuck), or no success for STALE_AFTER (no leader injecting)
  failing   the worker reported CANARY_FAILURE_THRESHOLD consecutive failures
  disabled  the CANARY_ENABLED flag is off
  unknown   no canary recorded yet, or Redis unreadable
"""

import time

from config import CANARY_FAILURE_THRESHOLD, CANARY_INTERVAL_SECONDS
from constants import CANARY_STATUS_KEY

STALE_AFTER = 3 * CANARY_INTERVAL_SECONDS  # tolerates two missed canaries


def record_injected(redis, now: float | None = None) -> None:
    ts = str(now if now is not None else time.time())
    redis.hset(CANARY_STATUS_KEY, "last_injected_at", ts)
    # Set once, ever: without it, a pipeline that never succeeded would look
    # "pending" forever, because a fresh canary is injected every interval.
    redis.hsetnx(CANARY_STATUS_KEY, "first_injected_at", ts)


def _ts(raw) -> float | None:
    try:
        return float(raw) if raw not in (None, "", b"") else None
    except (TypeError, ValueError):
        return None


def canary_status(redis, now: float | None = None, stale_after: float = STALE_AFTER) -> str:
    try:
        raw = redis.hgetall(CANARY_STATUS_KEY) or {}
    except Exception:
        return "unknown"
    status = {(k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
              for k, v in raw.items()}
    now = time.time() if now is None else now
    success = _ts(status.get("last_success_at"))
    injected = _ts(status.get("last_injected_at"))
    first_injected = _ts(status.get("first_injected_at")) or injected
    try:
        failures = int(status.get("consecutive_failures") or 0)
    except ValueError:
        failures = 0

    if failures >= CANARY_FAILURE_THRESHOLD:
        return "failing"
    if injected is not None and (success is None or injected > success):
        # The newest canary hasn't completed yet. Canaries keep being injected
        # every interval, so judge by how long it has been since the pipeline
        # last worked (or since the very first canary, if it never has).
        since = success if success is not None else first_injected
        return "stale" if now - since > stale_after else "pending"
    if success is not None:
        return "healthy" if now - success <= stale_after else "stale"
    return "unknown"
