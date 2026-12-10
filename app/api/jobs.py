from __future__ import annotations

from auth import get_current_user, require_role
from db.models.dead_letter import DeadLetterJob
from db.models.execution import Execution
from db.models.job import Job
from db.models.job_dependency import JobDependency
from db.models.retry_policy import RetryPolicy
from db.models.schedule import Schedule
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, Header, Query, Request
from logging_config import get_logger
from queues.redis_client import redis_client
from schemas.job import JobCreate
from services.audit_service import record_audit
from services.idempotency_service import (
    IdempotencyResult,
    claim_idempotency_key,
    compute_payload_hash,
    store_idempotency_response,
    validate_idempotency_key,
)
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from utils.client_ip import client_ip
from utils.pagination import CursorParams, cursor_params, paginate
from utils.sql import LIKE_ESCAPE_CHAR, escape_like

logger = get_logger("api.jobs")

router = APIRouter(prefix="/jobs", tags=["jobs"])


# ------------------------------------
# Helpers
# ------------------------------------

async def _load_dependencies_for_jobs(
    db: AsyncSession,
    job_ids: list[int],
) -> dict[int, list[dict]]:
    """Batch-load dependencies for a list of job IDs. Returns {job_id: [{id, name}]}."""
    if not job_ids:
        return {}

    result = await db.execute(
        select(JobDependency.job_id, JobDependency.depends_on_job_id)
        .where(JobDependency.job_id.in_(job_ids))
    )
    dep_rows = result.all()

    if not dep_rows:
        return {jid: [] for jid in job_ids}

    # Collect all parent IDs to batch-load names
    parent_ids = {row.depends_on_job_id for row in dep_rows}
    parent_result = await db.execute(
        select(Job.id, Job.name).where(Job.id.in_(parent_ids))
    )
    parent_names = {row.id: row.name for row in parent_result.all()}

    # Group by child job_id
    deps_map: dict[int, list[dict]] = {jid: [] for jid in job_ids}
    for row in dep_rows:
        deps_map.setdefault(row.job_id, []).append({
            "id": row.depends_on_job_id,
            "name": parent_names.get(row.depends_on_job_id, "Unknown"),
        })

    return deps_map


def _enrich_job_response(job: Job, deps: list[dict]) -> dict:
    """Build a JobResponse-compatible dict with dependency info."""
    return {
        "id": job.id,
        "name": job.name,
        "task_type": job.task_type,
        "payload": job.payload,
        "priority": job.priority,
        "rate_limit_per_min": job.rate_limit_per_min,
        "is_active": job.is_active,
        "webhook_url": job.webhook_url,
        "depends_on_job_ids": [d["id"] for d in deps],
        "depends_on_jobs": deps,
    }


async def _validate_dependencies_async(
    db: AsyncSession,
    user_id: int,
    depends_on_job_ids: list[int],
) -> None:
    """Async version of dependency validation for use in API endpoints."""
    from constants import MAX_DEPENDENCY_PARENTS

    if not depends_on_job_ids:
        return

    if len(depends_on_job_ids) > MAX_DEPENDENCY_PARENTS:
        raise api_error(
            ErrorCode.TOO_MANY_DEPENDENCIES,
            status_code=422,
            message=f"A job can depend on at most {MAX_DEPENDENCY_PARENTS} parent jobs",
        )

    if len(depends_on_job_ids) != len(set(depends_on_job_ids)):
        raise api_error(ErrorCode.DUPLICATE_DEPENDENCIES, status_code=422)

    # Batch-load parents
    result = await db.execute(
        select(Job).where(Job.id.in_(depends_on_job_ids))
    )
    parents = result.scalars().all()
    found_ids = {p.id for p in parents}

    for pid in depends_on_job_ids:
        if pid not in found_ids:
            raise api_error(
                ErrorCode.DEPENDENCY_NOT_FOUND,
                status_code=404,
                message=f"Parent job {pid} not found",
            )

    for parent in parents:
        if parent.user_id != user_id:
            raise api_error(
                ErrorCode.DEPENDENCY_FORBIDDEN,
                status_code=403,
                message=f"Cannot depend on job {parent.id}: belongs to another user",
            )


async def _detect_cycle_async(
    db: AsyncSession,
    child_job_id: int,
    proposed_parent_ids: list[int],
) -> bool:
    """Async cycle detection using BFS."""
    from collections import deque

    if not proposed_parent_ids:
        return False

    result = await db.execute(select(JobDependency))
    all_deps = result.scalars().all()

    parent_map: dict[int, set[int]] = {}
    for dep in all_deps:
        parent_map.setdefault(dep.job_id, set()).add(dep.depends_on_job_id)

    # Temporarily add proposed edges
    parent_map.setdefault(child_job_id, set()).update(proposed_parent_ids)

    visited: set[int] = set()
    queue: deque[int] = deque(proposed_parent_ids)

    while queue:
        node = queue.popleft()
        if node == child_job_id:
            return True
        if node in visited:
            continue
        visited.add(node)
        for parent in parent_map.get(node, set()):
            queue.append(parent)

    return False


# ------------------------------------
# Endpoints
# ------------------------------------

@router.get(
    "",
    summary="List jobs",
    description=(
        "Return the current user's jobs with dependency info, newest first, using cursor "
        "pagination (pass `next_cursor` / `prev_cursor` back as `cursor`). "
        "Optional filters: `q` (case-insensitive name search) and `is_active`."
    ),
)
async def list_jobs(
    page_params: CursorParams = Depends(cursor_params(default_size=20)),
    q: str | None = Query(None, min_length=1, max_length=100, description="Name contains (case-insensitive)"),
    is_active: bool | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    filters = [Job.user_id == current_user.id]
    if q is not None and q.strip():
        filters.append(Job.name.ilike(f"%{escape_like(q.strip())}%", escape=LIKE_ESCAPE_CHAR))
    if is_active is not None:
        filters.append(Job.is_active.is_(is_active))

    page = await paginate(db, select(Job).where(*filters), Job.id, resource="jobs", params=page_params)

    # Batch-load dependencies to avoid N+1 (Issue 3)
    job_ids = [j.id for j in page.items]
    deps_map = await _load_dependencies_for_jobs(db, job_ids)

    enriched = [_enrich_job_response(job, deps_map.get(job.id, [])) for job in page.items]
    return page.to_dict(enriched)


async def _replay_idempotent_job(
    db: AsyncSession, existing: Job, payload_hash: str, user_id: int, key: str,
) -> dict:
    """Return the job an Idempotency-Key already created (or reject a different body)."""
    if existing.idempotency_hash and existing.idempotency_hash != payload_hash:
        raise api_error(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, status_code=422)
    deps_map = await _load_dependencies_for_jobs(db, [existing.id])
    response = _enrich_job_response(existing, deps_map.get(existing.id, []))
    try:  # refill the Redis fast path (it may have lost the key)
        store_idempotency_response(redis_client, user_id, key, payload_hash, response)
    except Exception:
        logger.debug("Could not re-cache idempotency response")
    logger.info("Idempotency hit (database) for user %d", user_id)
    return response


async def _job_by_idempotency_key(db: AsyncSession, user_id: int, key: str) -> Job | None:
    result = await db.execute(select(Job).where(Job.user_id == user_id, Job.idempotency_key == key))
    return result.scalar_one_or_none()


@router.post(
    "",
    summary="Create a job",
    description="Create a new job with optional dependencies, webhook URL, and idempotency key. "
    "Supports api_call, string_manipulation, and math task types.",
)
async def create_job(
    payload: JobCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    # --- Idempotency check ---
    idem_active = False
    payload_hash = ""

    if idempotency_key is not None:
        try:
            validate_idempotency_key(idempotency_key)
        except ValueError as e:
            raise api_error(
                ErrorCode.IDEMPOTENCY_KEY_TOO_LONG,
                status_code=422,
                message=str(e),
            ) from None

        payload_hash = compute_payload_hash(payload.model_dump())

        try:
            check = claim_idempotency_key(
                redis_client, current_user.id, idempotency_key, payload_hash,
            )
        except Exception:
            # Redis down — fail-open (Issue 1 mitigation)
            logger.warning("Idempotency Redis unavailable, proceeding without")
            check = None

        if check is not None:
            if check.result == IdempotencyResult.CACHED:
                logger.info("Idempotency hit for user %d", current_user.id)
                return check.cached_response

            if check.result == IdempotencyResult.MISMATCH:
                raise api_error(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, status_code=422)

            if check.result == IdempotencyResult.IN_PROGRESS:
                raise api_error(ErrorCode.IDEMPOTENCY_IN_PROGRESS, status_code=409)

            # IdempotencyResult.NEW — proceed to create
            idem_active = True

        # Durable check: Redis is only the fast path. If it lost the key (restart
        # without persistence) or is down, Postgres still knows which job this
        # key created, so a client retry never creates a duplicate.
        existing = await _job_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing is not None:
            return await _replay_idempotent_job(db, existing, payload_hash, current_user.id, idempotency_key)

    # --- Dependency validation ---
    await _validate_dependencies_async(db, current_user.id, payload.depends_on_job_ids)

    if payload.depends_on_job_ids:
        # We don't know the new job's ID yet, so we can't do self-ref check here.
        # But we can detect cycles: the new job doesn't exist yet, so we use a
        # temporary sentinel. If any proposed parent can reach any other proposed parent,
        # that's already a cycle (handled by the existing graph).
        # For the actual new-job cycle check, we do it after creation.
        pass

    # --- Create job ---
    job = Job(
        user_id=current_user.id,
        name=payload.name,
        task_type=payload.task_type,
        payload=payload.payload,
        priority=payload.priority,
        rate_limit_per_min=payload.rate_limit_per_min,
        webhook_url=payload.webhook_url,
        idempotency_key=idempotency_key,
        idempotency_hash=payload_hash or None,
    )

    db.add(job)
    try:
        await db.flush()  # Get job.id before creating dependency rows
    except IntegrityError:
        # A concurrent request with the same Idempotency-Key won the race (the
        # unique (user_id, idempotency_key) index): return its job instead.
        await db.rollback()
        existing = await _job_by_idempotency_key(db, current_user.id, idempotency_key or "")
        if idempotency_key is None or existing is None:
            raise
        return await _replay_idempotent_job(db, existing, payload_hash, current_user.id, idempotency_key)

    # --- Create dependency rows ---
    if payload.depends_on_job_ids:
        # Now we have job.id — check for cycles
        has_cycle = await _detect_cycle_async(db, job.id, payload.depends_on_job_ids)
        if has_cycle:
            await db.rollback()
            raise api_error(ErrorCode.CIRCULAR_DEPENDENCY, status_code=400)

        for parent_id in payload.depends_on_job_ids:
            dep = JobDependency(job_id=job.id, depends_on_job_id=parent_id)
            db.add(dep)

    await db.commit()
    await db.refresh(job)

    # Build response with dependency info
    deps = [{"id": pid, "name": ""} for pid in payload.depends_on_job_ids]
    if payload.depends_on_job_ids:
        deps_map = await _load_dependencies_for_jobs(db, [job.id])
        deps = deps_map.get(job.id, deps)

    response_data = _enrich_job_response(job, deps)

    # --- Audit log ---
    record_audit(
        db,
        user_id=current_user.id,
        action="CREATE_JOB",
        resource_type="job",
        resource_id=str(job.id),
        detail=f"Created job '{job.name}' (type={job.task_type}, priority={job.priority})",
        ip_address=client_ip(request),
    )
    await db.commit()

    # --- Store idempotency response ---
    if idem_active:
        try:
            store_idempotency_response(
                redis_client,
                current_user.id,
                idempotency_key,
                payload_hash,
                response_data,
            )
        except Exception:
            logger.warning("Failed to store idempotency response, key will expire")

    return response_data


@router.get(
    "/{job_id}",
    summary="Get a job",
    description="Return a single job by ID, including dependency information.",
)
async def get_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Job).where(Job.id == job_id, Job.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)

    deps_map = await _load_dependencies_for_jobs(db, [job.id])
    return _enrich_job_response(job, deps_map.get(job.id, []))


@router.get(
    "/{job_id}/dependents",
    summary="Get job dependents",
    description="Return the full recursive tree of jobs that depend on this job.",
)
async def get_job_dependents(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the full recursive tree of jobs depending on this job."""
    result = await db.execute(
        select(Job).where(Job.id == job_id, Job.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)

    # BFS to collect all dependents
    from collections import deque

    dependents: list[dict] = []
    visited: set[int] = set()
    queue: deque[int] = deque([job_id])

    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)

        children_result = await db.execute(
            select(JobDependency.job_id)
            .where(JobDependency.depends_on_job_id == current)
        )
        child_ids = [row.job_id for row in children_result.all()]

        for cid in child_ids:
            if cid not in visited:
                child_result = await db.execute(
                    select(Job.id, Job.name).where(Job.id == cid)
                )
                child = child_result.first()
                if child:
                    dependents.append({"id": child.id, "name": child.name})
                queue.append(cid)

    return {"dependents": dependents}


@router.delete(
    "/{job_id}",
    status_code=204,
    summary="Delete a job",
    description="Delete a job and optionally cascade-delete all dependent jobs via ?cascade=true.",
)
async def delete_job(
    job_id: int,
    request: Request,
    cascade: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
):
    result = await db.execute(
        select(Job).where(Job.id == job_id, Job.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)

    if cascade:
        # Collect full dependent tree, delete from leaves to root
        from collections import deque

        all_ids: list[int] = []
        visited: set[int] = set()
        queue: deque[int] = deque([job_id])

        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)

            children_result = await db.execute(
                select(JobDependency.job_id)
                .where(JobDependency.depends_on_job_id == current)
            )
            child_ids = [row.job_id for row in children_result.all()]

            for cid in child_ids:
                if cid not in visited:
                    queue.append(cid)

            all_ids.append(current)

        # Reverse so leaves are deleted first
        all_ids.reverse()

        for jid in all_ids:
            await db.execute(delete(Schedule).where(Schedule.job_id == jid))
            await db.execute(delete(DeadLetterJob).where(DeadLetterJob.job_id == jid))
            await db.execute(delete(RetryPolicy).where(RetryPolicy.job_id == jid))
            await db.execute(delete(Execution).where(Execution.job_id == jid))
            await db.execute(delete(JobDependency).where(
                (JobDependency.job_id == jid) | (JobDependency.depends_on_job_id == jid)
            ))
            target = await db.execute(select(Job).where(Job.id == jid))
            target_job = target.scalar_one_or_none()
            if target_job:
                await db.delete(target_job)

        logger.info("Cascade deleted job %d and %d dependents", job_id, len(all_ids) - 1)

    else:
        # Simple delete — just the target job. FK CASCADE removes dependency rows.
        await db.execute(delete(Schedule).where(Schedule.job_id == job_id))
        await db.execute(delete(DeadLetterJob).where(DeadLetterJob.job_id == job_id))
        await db.execute(delete(RetryPolicy).where(RetryPolicy.job_id == job_id))
        await db.execute(delete(Execution).where(Execution.job_id == job_id))
        await db.execute(delete(JobDependency).where(
            (JobDependency.job_id == job_id) | (JobDependency.depends_on_job_id == job_id)
        ))
        await db.delete(job)

    detail_msg = f"Deleted job '{job.name}'"
    if cascade:
        detail_msg += f" (cascade, {len(all_ids) - 1} dependents)"
    record_audit(
        db,
        user_id=current_user.id,
        action="DELETE_JOB",
        resource_type="job",
        resource_id=str(job_id),
        detail=detail_msg,
        ip_address=client_ip(request),
    )
    await db.commit()


@router.get(
    "/{job_id}/webhook-deliveries",
    summary="List webhook deliveries",
    description="Return webhook delivery history for a job, newest first (cursor pagination).",
)
async def list_webhook_deliveries(
    job_id: int,
    page_params: CursorParams = Depends(cursor_params(default_size=20)),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List webhook delivery history for a job."""
    from db.models.webhook_delivery import WebhookDelivery

    # Verify job exists and belongs to user
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)
    if job.user_id != current_user.id and current_user.role != "ADMIN":
        raise api_error(ErrorCode.JOB_FORBIDDEN, status_code=403)

    page = await paginate(
        db,
        select(WebhookDelivery).where(WebhookDelivery.job_id == job_id),
        WebhookDelivery.id,
        resource="webhook-deliveries",
        params=page_params,
    )

    items = [
        {
            "id": d.id,
            "execution_id": d.execution_id,
            "webhook_url": d.webhook_url,
            "status": d.status,
            "attempt": d.attempt,
            "max_attempts": d.max_attempts,
            "http_status_code": d.http_status_code,
            "last_error": d.last_error,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "delivered_at": d.delivered_at.isoformat() if d.delivered_at else None,
        }
        for d in page.items
    ]

    return page.to_dict(items)
