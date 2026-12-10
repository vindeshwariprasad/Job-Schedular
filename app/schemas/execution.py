"""Public shape of an execution.

An explicit allow-list of fields: internal bookkeeping (worker_id = host and
pid, lease_token, heartbeat_at) must never reach API clients.
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ExecutionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    execution_id: str
    job_id: int
    trace_id: str | None = None
    status: str
    attempt: int | None = None
    schedule_delay_seconds: float | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    error: str | None = None
    result: Any = None
