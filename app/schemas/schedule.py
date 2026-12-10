from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ScheduleCreate(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {"cron_expression": "*/5 * * * *", "max_runs": 100}
    })

    cron_expression: str = Field(
        ...,
        max_length=1000,  # transport limit; the cron validator enforces 100 with a clear message
        json_schema_extra={"example": "*/5 * * * *"},
        description="5-field cron (minute hour day-of-month month day-of-week) or @hourly/@daily/...; UTC",
    )
    max_runs: int | None = Field(
        None,
        ge=1,
        description="Maximum number of times to run. null = unlimited"
    )

class SchedulePreviewRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {"cron_expression": "0 9 * * mon-fri", "count": 5}
    })

    # Generous transport limit; the cron validator enforces the real 100-char
    # limit with a precise message. This only stops huge bodies early.
    cron_expression: str = Field(..., max_length=1000)
    count: int = Field(5, ge=1, le=10, description="How many upcoming run times to return")


class SchedulePreviewResponse(BaseModel):
    cron_expression: str = Field(..., description="Normalized 5-field form that would be stored")
    next_runs: list[datetime] = Field(..., description="Upcoming run times in UTC")


class ScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    cron_expression: str
    next_run_at: datetime | None
    status: str
    max_runs: int | None
    run_count: int
