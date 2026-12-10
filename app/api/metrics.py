import os

import httpx
from auth import get_current_user
from db.models.user import User
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, Response
from logging_config import get_logger
from prometheus_client import CONTENT_TYPE_LATEST

logger = get_logger("api.worker_metrics")

# Where the worker serves its Prometheus metrics. In Docker this must name the
# worker service (set in docker-compose*.yml): "localhost" inside the API
# container is the API itself, so the default only works for local dev.
WORKER_METRICS_URL = os.getenv("WORKER_METRICS_URL", "http://localhost:9101")
# The dashboard polls this every few seconds: fail fast instead of hanging.
WORKER_METRICS_TIMEOUT = float(os.getenv("WORKER_METRICS_TIMEOUT", "2"))

router = APIRouter(prefix="/worker", tags=["worker-metrics"])


@router.get(
    "/metrics",
    summary="Worker metrics",
    description="Proxy Prometheus metrics from the worker process (signed-in users only). "
    "Returns 503 WORKER_METRICS_UNAVAILABLE if the worker can't be reached.",
)
async def worker_metrics(_user: User = Depends(get_current_user)):
    try:
        async with httpx.AsyncClient(timeout=WORKER_METRICS_TIMEOUT) as client:
            resp = await client.get(f"{WORKER_METRICS_URL}/metrics")
            resp.raise_for_status()
    except httpx.HTTPError as e:
        # Expected while a worker restarts: one log line, a clean 503 (not a 500 + traceback).
        logger.warning("Worker metrics unavailable at %s: %s", WORKER_METRICS_URL, type(e).__name__)
        raise api_error(ErrorCode.WORKER_METRICS_UNAVAILABLE, status_code=503) from None

    return Response(content=resp.text, media_type=CONTENT_TYPE_LATEST)
