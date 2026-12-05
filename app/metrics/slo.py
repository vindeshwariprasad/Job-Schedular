"""SLI/SLO calculation module.

Computes Service Level Indicators from the executions table across
multiple time windows (24h, 7d, 30d) and derives error budgets.

Supports both PostgreSQL (production) and SQLite (tests) by using
a Python-side fallback for percentile calculations when the DB
dialect lacks ``percentile_cont``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from config import (
    SLO_LATENCY_P99_TARGET,
    SLO_SUCCESS_RATE_TARGET,
    SLO_TIMELINESS_TARGET,
    SLO_TIMELINESS_THRESHOLD_SECONDS,
)
from db.models.execution import Execution
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

# Windows we report on, keyed by label
WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

ERROR_BUDGET_WINDOW = "30d"


async def compute_slo_report(db: AsyncSession) -> dict:
    """Return full SLO report with all windows and error budget."""
    now = datetime.now(UTC)
    windows = {}
    for label, delta in WINDOWS.items():
        cutoff = now - delta
        windows[label] = await _compute_window(db, cutoff)

    # Error budget based on 30d window
    w30 = windows.get(ERROR_BUDGET_WINDOW, {})
    error_budget = _compute_error_budget(w30)

    return {"windows": windows, "error_budget": error_budget}


async def _compute_window(db: AsyncSession, cutoff: datetime) -> dict:
    """Compute all 3 SLIs for a single time window."""
    success_rate = await _compute_success_rate(db, cutoff)
    latency_p99 = await _compute_latency_p99(db, cutoff)
    timeliness = await _compute_timeliness(db, cutoff)
    return {
        "success_rate": success_rate,
        "latency_p99_seconds": latency_p99,
        "schedule_timeliness": timeliness,
    }


async def _compute_success_rate(db: AsyncSession, cutoff: datetime) -> dict:
    """Success rate = successful / (successful + failed).

    Only counts terminal executions (SUCCESS, FAILED). Excludes
    PENDING, RUNNING, BLOCKED which haven't completed yet.
    """
    result = await db.execute(
        select(
            func.count(Execution.id).label("total"),
            func.sum(case((Execution.status == "SUCCESS", 1), else_=0)).label("success"),
            func.sum(case((Execution.status == "FAILED", 1), else_=0)).label("failed"),
        ).where(
            Execution.created_at >= cutoff,
            Execution.status.in_(["SUCCESS", "FAILED"]),
        )
    )
    row = result.one()
    total = row.total or 0
    success = int(row.success or 0)
    failed = int(row.failed or 0)

    if total == 0:
        return {
            "target": SLO_SUCCESS_RATE_TARGET,
            "current": None,
            "compliant": None,
            "total": 0,
            "successful": 0,
            "failed": 0,
        }

    current = success / total
    return {
        "target": SLO_SUCCESS_RATE_TARGET,
        "current": round(current, 6),
        "compliant": current >= SLO_SUCCESS_RATE_TARGET,
        "total": total,
        "successful": success,
        "failed": failed,
    }


async def _compute_latency_p99(db: AsyncSession, cutoff: datetime) -> dict:
    """P99 execution latency from finished_at - started_at.

    Uses Python-side calculation for SQLite compatibility.
    """
    result = await db.execute(
        select(
            Execution.started_at,
            Execution.finished_at,
        ).where(
            Execution.created_at >= cutoff,
            Execution.started_at.is_not(None),
            Execution.finished_at.is_not(None),
        ).order_by(
            # Order by duration ascending for percentile calculation
            (Execution.finished_at - Execution.started_at).asc()
        )
    )
    rows = result.all()

    if not rows:
        return {
            "target": SLO_LATENCY_P99_TARGET,
            "current": None,
            "compliant": None,
        }

    # Compute durations in Python (SQLite-compatible)
    durations = []
    for row in rows:
        started = row.started_at
        finished = row.finished_at
        if started and finished:
            delta = (finished - started).total_seconds()
            durations.append(delta)

    if not durations:
        return {
            "target": SLO_LATENCY_P99_TARGET,
            "current": None,
            "compliant": None,
        }

    durations.sort()
    p99_index = int(len(durations) * 0.99)
    # Clamp to last element
    p99_index = min(p99_index, len(durations) - 1)
    p99 = durations[p99_index]

    return {
        "target": SLO_LATENCY_P99_TARGET,
        "current": round(p99, 3),
        "compliant": p99 <= SLO_LATENCY_P99_TARGET,
    }


async def _compute_timeliness(db: AsyncSession, cutoff: datetime) -> dict:
    """Schedule timeliness = % of scheduled executions delivered within threshold.

    Only considers executions where schedule_delay_seconds IS NOT NULL
    (i.e., scheduler-created executions, not DLQ replays).
    """
    result = await db.execute(
        select(
            func.count(Execution.id).label("total"),
            func.sum(
                case(
                    (Execution.schedule_delay_seconds <= SLO_TIMELINESS_THRESHOLD_SECONDS, 1),
                    else_=0,
                )
            ).label("on_time"),
        ).where(
            Execution.created_at >= cutoff,
            Execution.schedule_delay_seconds.is_not(None),
        )
    )
    row = result.one()
    total = row.total or 0
    on_time = int(row.on_time or 0)

    if total == 0:
        return {
            "target": SLO_TIMELINESS_TARGET,
            "current": None,
            "compliant": None,
            "total_scheduled": 0,
            "on_time": 0,
        }

    current = on_time / total
    return {
        "target": SLO_TIMELINESS_TARGET,
        "current": round(current, 6),
        "compliant": current >= SLO_TIMELINESS_TARGET,
        "total_scheduled": total,
        "on_time": on_time,
    }


def _compute_error_budget(window_data: dict) -> dict:
    """Derive error budget from the 30d success rate window."""
    sr = window_data.get("success_rate", {})
    total = sr.get("total", 0)
    failed = sr.get("failed", 0)
    target = SLO_SUCCESS_RATE_TARGET

    if total == 0:
        return {
            "window": ERROR_BUDGET_WINDOW,
            "target": target,
            "total_executions": 0,
            "allowed_failures": 0,
            "actual_failures": 0,
            "budget_remaining": 0,
            "budget_remaining_percent": None,
            "exhausted": False,
        }

    allowed = (1 - target) * total
    remaining = allowed - failed
    remaining_pct = (remaining / allowed * 100) if allowed > 0 else 0.0

    return {
        "window": ERROR_BUDGET_WINDOW,
        "target": target,
        "total_executions": total,
        "allowed_failures": round(allowed, 1),
        "actual_failures": failed,
        "budget_remaining": round(remaining, 1),
        "budget_remaining_percent": round(max(0, remaining_pct), 1),
        "exhausted": remaining <= 0,
    }
