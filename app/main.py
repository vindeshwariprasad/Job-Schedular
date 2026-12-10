import asyncio
import logging
import os
import traceback
import uuid
from contextlib import asynccontextmanager

from api import auth, jobs, schedules
from api import metrics as worker_metrics_api
from api.admin_audit import router as admin_audit_router
from api.admin_dlq import router as admin_dlq_router
from api.admin_features import router as admin_features_router
from api.admin_users import router as admin_users_router
from auth import decode_token, user_for_token
from config import API_RATE_LIMIT, API_RATE_WINDOW, AUTH_RATE_LIMIT, AUTH_RATE_WINDOW, TRUSTED_PROXY_COUNT
from db.session import async_engine, get_db
from errors import ErrorCode
from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from logging_config import get_logger
from metrics.prometheus import (
    api_rate_limit_fail_open_total,
    api_rate_limit_redis_failures_total,
    api_rate_limit_rejections_total,
    redis_up,
)
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess
from queues.rate_limiter import check_rate_limit
from queues.redis_client import redis_client
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from utils.canary_status import canary_status
from utils.client_ip import client_ip
from utils.feature_flags import is_feature_enabled
from websocket.connection_manager import manager as ws_manager
from websocket.redis_listener import listen_to_execution_updates

logger = get_logger("api.main")
_uvicorn_logger = logging.getLogger("uvicorn.error")

# ─── Paths that bypass rate limiting ──────────
_SKIP_PATHS = frozenset({"/health", "/metrics", "/docs", "/redoc", "/openapi.json"})
_AUTH_PATHS = frozenset({"/api/v1/auth/login", "/api/v1/auth/register"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# ─── Helpers ──────────────────────────────────
def _validate_uuid(value: str) -> str:
    """Return *value* if it is a valid UUID, otherwise generate a new one."""
    try:
        uuid.UUID(value)
        return value
    except (ValueError, AttributeError):
        return str(uuid.uuid4())


def _get_client_ip(request: Request) -> str:
    """The real client IP, respecting trusted proxies (see utils/client_ip.py)."""
    return client_ip(request, TRUSTED_PROXY_COUNT) or "unknown"


# ─── Correlation ID Middleware ────────────────
class CorrelationIDMiddleware(BaseHTTPMiddleware):
    """Injects a validated UUID X-Request-ID into every request/response."""

    async def dispatch(self, request: Request, call_next):
        raw_id = request.headers.get("X-Request-ID", "")
        request_id = _validate_uuid(raw_id) if raw_id else str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


# ─── Rate Limit Middleware ────────────────────
class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Per-user (authenticated) or per-IP (auth endpoints) rate limiting.

    Injects ``X-RateLimit-*`` headers on every API response.
    Returns 429 when quota exhausted, 503 when Redis unreachable.
    Fails open on unexpected middleware errors.
    """

    async def dispatch(self, request: Request, call_next):  # noqa: C901
        path = request.url.path

        # Skip non-API paths
        if path in _SKIP_PATHS or path.startswith("/ws/"):
            return await call_next(request)

        try:
            return await self._rate_limited_dispatch(request, call_next, path)
        except Exception as exc:
            # Fail-open: middleware bug should not break the API
            logger.error("RateLimitMiddleware unexpected error: %s", exc, exc_info=True)
            return await call_next(request)

    async def _rate_limited_dispatch(
        self, request: Request, call_next, path: str,
    ) -> Response:
        # Determine rate limit key and parameters
        if path in _AUTH_PATHS:
            client_ip = _get_client_ip(request)
            rl_key = f"api_rate:ip:{client_ip}"
            rl_limit = AUTH_RATE_LIMIT
            rl_window = AUTH_RATE_WINDOW
            identity = client_ip
        else:
            # Authenticated endpoint — extract user_id from JWT
            auth_header = request.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return await call_next(request)
            token = auth_header[7:]
            user_id = decode_token(token)
            if user_id is None:
                return await call_next(request)
            rl_key = f"api_rate:user:{user_id}"
            rl_limit = API_RATE_LIMIT
            rl_window = API_RATE_WINDOW
            identity = f"user:{user_id}"

        # Check rate limit via Redis
        try:
            result = await asyncio.to_thread(
                check_rate_limit, redis_client, rl_key, rl_limit, rl_window,
            )
        except (ConnectionError, TimeoutError, RedisError) as exc:
            api_rate_limit_redis_failures_total.inc()
            # Reads fail OPEN: without Redis we can't count requests, but taking
            # the whole API down (dashboards, lists, health views) is worse than
            # serving reads unthrottled for a while. Writes and login/register
            # stay fail-CLOSED: limits on state changes and brute-force
            # protection are never silently bypassed.
            if request.method in _SAFE_METHODS and path not in _AUTH_PATHS:
                api_rate_limit_fail_open_total.inc()
                logger.warning("Redis unavailable for rate limiting; serving %s %s unthrottled", request.method, path)
                return await call_next(request)
            logger.error("Redis unavailable for API rate limiting: %s", exc, exc_info=True)
            return JSONResponse(
                status_code=503,
                content={
                    "error_code": str(ErrorCode.SERVICE_UNAVAILABLE),
                    "detail": "Rate limiting service temporarily unavailable.",
                },
                headers={"Retry-After": "30"},
            )

        # Rate limited → 429
        if not result.allowed:
            api_rate_limit_rejections_total.inc()
            logger.warning(
                "Rate limit exceeded for %s on %s %s",
                identity, request.method, path,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error_code": str(ErrorCode.RATE_LIMITED),
                    "detail": "Too many requests. Please try again later.",
                },
                headers={
                    "X-RateLimit-Limit": str(result.limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(result.reset_at),
                    "Retry-After": str(rl_window),
                },
            )

        # Allowed — call downstream and inject headers
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(result.limit)
        response.headers["X-RateLimit-Remaining"] = str(result.remaining)
        response.headers["X-RateLimit-Reset"] = str(result.reset_at)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Auto-promote ADMIN_EMAIL user on startup
    from auth import promote_admin_on_startup
    from db.session import AsyncSessionLocal, record_connection_budget_async

    await record_connection_budget_async()

    async with AsyncSessionLocal() as session:
        await promote_admin_on_startup(session)

    task = asyncio.create_task(listen_to_execution_updates())
    _uvicorn_logger.info("Started Redis pub/sub listener for WebSocket updates")
    yield
    task.cancel()
    await async_engine.dispose()


app = FastAPI(
    lifespan=lifespan,
    title="Job Scheduler API",
    description=(
        "A distributed job scheduling system with cron-based scheduling, "
        "retry policies, dead letter queues, and rate limiting.\n\n"
        "## Features\n"
        "- **Jobs**: Create and manage jobs (API calls or scripts)\n"
        "- **Schedules**: Cron-based scheduling with pause/resume support\n"
        "- **Executions**: Track job runs with automatic retries\n"
        "- **DLQ**: Dead letter queue for failed jobs with replay capability\n"
        "- **Metrics**: Prometheus-compatible observability"
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# ─── Middleware Stack ─────────────────────────
# (added bottom-to-top: last added = outermost = runs first)
cors_origins = os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Idempotency-Key"],
    expose_headers=[
        "X-Request-ID",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "Retry-After",
    ],
)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(CorrelationIDMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)


# ─── Global Exception Handler ─────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from fastapi.exceptions import HTTPException as FastAPIHTTPException
    from starlette.exceptions import HTTPException as StarletteHTTPException

    if isinstance(exc, (FastAPIHTTPException, StarletteHTTPException)):
        raise exc

    request_id = getattr(request.state, "request_id", "unknown")
    _uvicorn_logger.error(
        "Unhandled error on %s %s [request_id=%s]: %s",
        request.method, request.url.path, request_id, exc,
    )
    _uvicorn_logger.debug(traceback.format_exc())
    return JSONResponse(
        status_code=500,
        content={
            "error_code": str(ErrorCode.INTERNAL_ERROR),
            "detail": "Internal server error",
            "request_id": request_id,
        },
    )


# ─── Health Check ──────────────────────────────
@app.get("/health", tags=["monitoring"])
async def health_check():
    """Liveness of this API's dependencies, plus the job pipeline's canary.

    The HTTP status depends only on Postgres and Redis: those are what this
    process needs to serve requests. The canary reports the scheduler ->
    queue -> worker pipeline; it's informational, so a load balancer doesn't
    pull healthy API instances because workers are down.
    """
    checks = {"status": "healthy", "postgres": "up", "redis": "up", "canary": "unknown"}
    is_healthy = True

    try:
        async with async_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        checks["postgres"] = "down"
        is_healthy = False

    try:
        redis_client.ping()
        redis_up.set(1)
    except Exception:
        checks["redis"] = "down"
        redis_up.set(0)
        is_healthy = False

    if checks["redis"] == "up":
        checks["canary"] = (
            canary_status(redis_client) if is_feature_enabled("CANARY_ENABLED", redis_client) else "disabled"
        )

    if not is_healthy:
        checks["status"] = "unhealthy"
        return JSONResponse(content=checks, status_code=503)

    return checks


def _metrics_payload() -> bytes:
    """Prometheus exposition for this API.

    Under gunicorn (production) each worker process keeps its own metrics, so
    a scrape would see only whichever process answered. With
    PROMETHEUS_MULTIPROC_DIR set, values are written to shared files and
    aggregated across all live processes here.
    """
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry)
    return generate_latest()


@app.get("/metrics", tags=["monitoring"])
async def metrics():
    return Response(
        content=_metrics_payload(),
        media_type=CONTENT_TYPE_LATEST,
    )


# ─── WebSocket ────────────────────────────────
@app.websocket("/ws/executions")
async def websocket_executions(
    websocket: WebSocket, token: str = Query(...), db: AsyncSession = Depends(get_db),
):
    # Same check as every API endpoint: valid signature, user still exists,
    # token not revoked (a signature-only check let revoked tokens subscribe).
    try:
        user_id = (await user_for_token(token, db)).id
    except StarletteHTTPException:
        await websocket.close(code=4001, reason="Invalid or expired token")
        return
    finally:
        # Release the DB connection now: the socket may stay open for hours,
        # and holding a pooled connection per dashboard would exhaust the pool.
        await db.close()

    await ws_manager.connect(user_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await ws_manager.disconnect(user_id, websocket)


# ─── API Versioning ────────────────────────────
v1 = APIRouter(prefix="/api/v1")
v1.include_router(auth.router)
v1.include_router(jobs.router)
v1.include_router(schedules.router)
v1.include_router(schedules.preview_router)
v1.include_router(worker_metrics_api.router)
v1.include_router(admin_dlq_router)
v1.include_router(admin_users_router)
v1.include_router(admin_features_router)
v1.include_router(admin_audit_router)
app.include_router(v1)
