import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool

BASE_DIR = Path(__file__).resolve().parent.parent
env_path = BASE_DIR / ".env"

load_dotenv(dotenv_path=env_path)

# Imported after load_dotenv so .env values are visible to config.
from config import MAX_WORKERS  # noqa: E402
from db.pool import (  # noqa: E402
    check_connection_budget,
    make_instrumented_pool,
    pool_settings_from_env,
)
from logging_config import get_logger  # noqa: E402

logger = get_logger("db.session")

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is required. "
        "Example: postgresql+asyncpg://user:pass@localhost:5432/job_schedular"
    )

# Which process this is (api / worker / scheduler). Each entry point sets a
# default; it labels pool metrics and picks pool-size defaults.
SERVICE_NAME = os.getenv("SERVICE_NAME", "api")
POOL_SETTINGS = pool_settings_from_env(SERVICE_NAME, MAX_WORKERS)

# ─── Async engine (for FastAPI API routes) ─────────────
# Convert psycopg2 URL to asyncpg if needed
ASYNC_DATABASE_URL = DATABASE_URL.replace(
    "postgresql+psycopg2://", "postgresql+asyncpg://"
).replace(
    "postgresql://", "postgresql+asyncpg://"
)

# Engines open no connections until first use, so the engine a process
# never uses (e.g. the sync one in the API) costs nothing and does not
# count toward db_pool_capacity.
async_engine = create_async_engine(
    ASYNC_DATABASE_URL,
    pool_pre_ping=True,
    poolclass=make_instrumented_pool(AsyncAdaptedQueuePool, SERVICE_NAME, "async", POOL_SETTINGS),
    **POOL_SETTINGS.engine_kwargs(),
)

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


# ─── Sync engine (for scheduler & worker processes) ────
# These run in separate processes with ThreadPoolExecutor
# where sync DB access is the natural fit.
SYNC_DATABASE_URL = DATABASE_URL
if "asyncpg" in SYNC_DATABASE_URL:
    SYNC_DATABASE_URL = SYNC_DATABASE_URL.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )

sync_engine = create_engine(
    SYNC_DATABASE_URL,
    pool_pre_ping=True,
    poolclass=make_instrumented_pool(QueuePool, SERVICE_NAME, "sync", POOL_SETTINGS),
    **POOL_SETTINGS.engine_kwargs(),
)

SessionLocal = sessionmaker(
    bind=sync_engine,
    autoflush=False,
    autocommit=False,
)


def _log_pool_settings() -> None:
    logger.info(
        "DB pool configured: service=%s pool_size=%d max_overflow=%d timeout=%ss recycle=%ss",
        SERVICE_NAME, POOL_SETTINGS.pool_size, POOL_SETTINGS.max_overflow,
        POOL_SETTINGS.pool_timeout, POOL_SETTINGS.pool_recycle,
    )


def record_connection_budget_sync() -> None:
    """Worker/scheduler startup: read max_connections once and check the budget."""
    _log_pool_settings()
    try:
        with sync_engine.connect() as conn:
            max_conn = int(conn.execute(text("SHOW max_connections")).scalar())
    except Exception as e:
        logger.warning("Could not read Postgres max_connections: %s", e)
        return
    check_connection_budget(SERVICE_NAME, POOL_SETTINGS, max_conn)


async def record_connection_budget_async() -> None:
    """API startup: read max_connections once and check the budget."""
    _log_pool_settings()
    try:
        async with async_engine.connect() as conn:
            max_conn = int((await conn.execute(text("SHOW max_connections"))).scalar())
    except Exception as e:
        logger.warning("Could not read Postgres max_connections: %s", e)
        return
    check_connection_budget(SERVICE_NAME, POOL_SETTINGS, max_conn)
