"""Retention: keep the history tables from growing without limit.

Run by the scheduler leader every RETENTION_INTERVAL seconds:

* Finished executions (SUCCESS/FAILED) whose finished_at is older than
  EXECUTION_RETENTION_DAYS are deleted together with their execution_events,
  except:
    - each job's latest finished execution: dependency checks read it
      (check_parents_satisfied), so deleting it would leave children BLOCKED;
    - executions a DLQ entry still points to: an admin may inspect or replay
      them. They become eligible once the DLQ entry itself expires.
* DLQ entries older than DLQ_RETENTION_DAYS are deleted.

Deletes run in small batches, each in its own short transaction, so no long
lock is held and the hot paths (claiming, heartbeats) are not blocked. A run
stops after max_batches so one pass is bounded; anything left is picked up by
the next run. A setting of 0 disables that rule.
"""

from datetime import UTC, datetime, timedelta

from config import DLQ_RETENTION_DAYS, EXECUTION_RETENTION_DAYS
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import ExecutionEvent
from logging_config import get_logger
from metrics.prometheus import retention_deleted_total
from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.orm import Session, aliased

logger = get_logger("scheduler.retention")

BATCH_SIZE = 1000
MAX_BATCHES = 50  # per table per run: at most 50k rows, so one pass stays short

_TERMINAL = (ExecutionStatus.SUCCESS, ExecutionStatus.FAILED)


def _expired_execution_batch(db: Session, cutoff: datetime, limit: int) -> list[tuple[int, str]]:
    newer = aliased(Execution)
    has_newer_finished = exists().where(
        newer.job_id == Execution.job_id,
        newer.status.in_(_TERMINAL),
        or_(
            newer.created_at > Execution.created_at,
            and_(newer.created_at == Execution.created_at, newer.id > Execution.id),
        ),
    )
    in_dlq = exists().where(DeadLetterJob.execution_id == Execution.execution_id)
    rows = db.execute(
        select(Execution.id, Execution.execution_id)
        .where(
            Execution.status.in_(_TERMINAL),
            Execution.finished_at < cutoff,
            has_newer_finished,
            ~in_dlq,
        )
        .order_by(Execution.finished_at)
        .limit(limit)
    ).all()
    return [(r[0], r[1]) for r in rows]


def purge_executions(db: Session, days: int, batch_size: int = BATCH_SIZE, max_batches: int = MAX_BATCHES) -> int:
    """Delete old finished executions and their events. Returns executions deleted."""
    if days <= 0:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=days)
    total = 0
    for _ in range(max_batches):
        batch = _expired_execution_batch(db, cutoff, batch_size)
        if not batch:
            break
        ids = [b[0] for b in batch]
        uuids = [b[1] for b in batch]
        events = db.execute(delete(ExecutionEvent).where(ExecutionEvent.execution_id.in_(uuids))).rowcount
        deleted = db.execute(delete(Execution).where(Execution.id.in_(ids))).rowcount
        db.commit()
        retention_deleted_total.labels(table="execution_events").inc(events or 0)
        retention_deleted_total.labels(table="executions").inc(deleted or 0)
        total += deleted or 0
        if len(batch) < batch_size:
            break
    return total


def purge_dead_letters(db: Session, days: int, batch_size: int = BATCH_SIZE, max_batches: int = MAX_BATCHES) -> int:
    """Delete DLQ entries older than `days`. Returns rows deleted."""
    if days <= 0:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=days)
    total = 0
    for _ in range(max_batches):
        ids = db.execute(
            select(DeadLetterJob.id).where(DeadLetterJob.failed_at < cutoff).order_by(DeadLetterJob.id).limit(batch_size)
        ).scalars().all()
        if not ids:
            break
        deleted = db.execute(delete(DeadLetterJob).where(DeadLetterJob.id.in_(ids))).rowcount
        db.commit()
        retention_deleted_total.labels(table="dead_letter_jobs").inc(deleted or 0)
        total += deleted or 0
        if len(ids) < batch_size:
            break
    return total


def run_retention(
    db: Session,
    execution_days: int = EXECUTION_RETENTION_DAYS,
    dlq_days: int = DLQ_RETENTION_DAYS,
) -> dict[str, int]:
    """One retention pass. DLQ first, so executions it released are purged in the same run."""
    result = {
        "dead_letter_jobs": purge_dead_letters(db, dlq_days),
        "executions": purge_executions(db, execution_days),
    }
    if any(result.values()):
        logger.info("Retention deleted %s", result)
    return result
