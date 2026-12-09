from datetime import UTC, datetime

from auth import get_current_user, require_role
from croniter import croniter
from db.models.job import Job
from db.models.schedule import Schedule, ScheduleStatus
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, Request
from schemas.schedule import ScheduleCreate, ScheduleResponse
from services.audit_service import record_audit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/jobs", tags=["schedules"])


async def _get_user_job(job_id: int, db: AsyncSession, current_user: User) -> Job:
    result = await db.execute(
        select(Job).where(Job.id == job_id, Job.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()
    if not job:
        raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)
    return job


@router.post(
    "/{job_id}/schedule",
    response_model=ScheduleResponse,
    summary="Create a schedule",
    description="Attach a cron-based schedule to a job. Only one schedule per job is allowed.",
)
async def create_schedule(
    job_id: int,
    payload: ScheduleCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
):
    await _get_user_job(job_id, db, current_user)

    # Prevent duplicate schedule
    result = await db.execute(select(Schedule).where(Schedule.job_id == job_id))
    if result.scalar_one_or_none():
        raise api_error(ErrorCode.SCHEDULE_EXISTS, status_code=409)

    # Validate cron
    now = datetime.now(UTC)
    try:
        cron = croniter(payload.cron_expression, now)
        next_run_at = cron.get_next(datetime)
    except Exception:
        raise api_error(ErrorCode.INVALID_CRON, status_code=400) from None

    schedule = Schedule(
        job_id=job_id,
        cron_expression=payload.cron_expression,
        next_run_at=next_run_at,
        status=ScheduleStatus.ACTIVE,
        max_runs=payload.max_runs,
        run_count=0,
    )

    db.add(schedule)
    record_audit(
        db,
        user_id=current_user.id,
        action="CREATE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(job_id),
        detail=f"Created schedule for job {job_id} (cron='{payload.cron_expression}')",
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(schedule)

    return schedule


@router.get(
    "/{job_id}/schedule",
    response_model=ScheduleResponse,
    summary="Get schedule",
    description="Return the schedule attached to a job.",
)
async def get_schedule(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _get_user_job(job_id, db, current_user)
    result = await db.execute(select(Schedule).where(Schedule.job_id == job_id))
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise api_error(ErrorCode.SCHEDULE_NOT_FOUND, status_code=404)
    return schedule


@router.patch(
    "/{job_id}/schedule/pause",
    response_model=ScheduleResponse,
    summary="Pause a schedule",
    description="Pause an active schedule. Completed schedules cannot be paused.",
)
async def pause_schedule(
    job_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
):
    await _get_user_job(job_id, db, current_user)
    result = await db.execute(select(Schedule).where(Schedule.job_id == job_id))
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise api_error(ErrorCode.SCHEDULE_NOT_FOUND, status_code=404)

    if schedule.status == ScheduleStatus.COMPLETED:
        raise api_error(ErrorCode.SCHEDULE_COMPLETED, status_code=400)

    schedule.status = ScheduleStatus.PAUSED
    record_audit(
        db,
        user_id=current_user.id,
        action="PAUSE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(job_id),
        detail=f"Paused schedule for job {job_id}",
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(schedule)
    return schedule


@router.patch(
    "/{job_id}/schedule/resume",
    response_model=ScheduleResponse,
    summary="Resume a schedule",
    description="Resume a paused schedule. Recalculates next run time from now.",
)
async def resume_schedule(
    job_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
):
    await _get_user_job(job_id, db, current_user)
    result = await db.execute(select(Schedule).where(Schedule.job_id == job_id))
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise api_error(ErrorCode.SCHEDULE_NOT_FOUND, status_code=404)

    if schedule.status != ScheduleStatus.PAUSED:
        raise api_error(ErrorCode.SCHEDULE_NOT_PAUSED, status_code=400)

    # Recalculate next_run_at from now
    now = datetime.now(UTC)
    cron = croniter(schedule.cron_expression, now)
    schedule.next_run_at = cron.get_next(datetime)
    schedule.status = ScheduleStatus.ACTIVE
    record_audit(
        db,
        user_id=current_user.id,
        action="RESUME_SCHEDULE",
        resource_type="schedule",
        resource_id=str(job_id),
        detail=f"Resumed schedule for job {job_id}",
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    await db.refresh(schedule)
    return schedule


@router.delete(
    "/{job_id}/schedule",
    status_code=204,
    summary="Delete a schedule",
    description="Remove the schedule from a job.",
)
async def delete_schedule(
    job_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("USER")),
):
    await _get_user_job(job_id, db, current_user)
    result = await db.execute(select(Schedule).where(Schedule.job_id == job_id))
    schedule = result.scalar_one_or_none()
    if not schedule:
        raise api_error(ErrorCode.SCHEDULE_NOT_FOUND, status_code=404)

    record_audit(
        db,
        user_id=current_user.id,
        action="DELETE_SCHEDULE",
        resource_type="schedule",
        resource_id=str(job_id),
        detail=f"Deleted schedule for job {job_id}",
        ip_address=request.client.host if request.client else None,
    )
    await db.delete(schedule)
    await db.commit()
