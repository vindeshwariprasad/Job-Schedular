"""Shared fixtures for integration tests that use real PostgreSQL and Redis.

These fixtures connect to live databases configured via environment variables:
  - INTEGRATION_DATABASE_URL  (PostgreSQL, e.g. postgresql+asyncpg://...)
  - INTEGRATION_REDIS_URL     (Redis, e.g. redis://localhost:6379/2)

Locally: set these in your .env file (gitignored).
CI:      GitHub Actions spins up ephemeral containers with default credentials.
"""

import os

import pytest
import pytest_asyncio
import redis
from db.base import Base
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
INTEGRATION_DB_URL = os.getenv("INTEGRATION_DATABASE_URL")
INTEGRATION_REDIS_URL = os.getenv("INTEGRATION_REDIS_URL")

skip_no_pg = pytest.mark.skipif(
    not INTEGRATION_DB_URL,
    reason="INTEGRATION_DATABASE_URL not set — skipping PostgreSQL integration tests",
)
skip_no_redis = pytest.mark.skipif(
    not INTEGRATION_REDIS_URL,
    reason="INTEGRATION_REDIS_URL not set — skipping Redis integration tests",
)


def _sync_url(async_url: str) -> str:
    """Convert an asyncpg URL to psycopg2 for the sync engine."""
    return (
        async_url
        .replace("postgresql+asyncpg://", "postgresql+psycopg2://")
        .replace("postgresql://", "postgresql+psycopg2://")
    )


# ---------------------------------------------------------------------------
# PostgreSQL fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def pg_sync_engine():
    """Session-scoped sync engine — creates tables once."""
    if not INTEGRATION_DB_URL:
        pytest.skip("INTEGRATION_DATABASE_URL not set")
    engine = create_engine(_sync_url(INTEGRATION_DB_URL), pool_pre_ping=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def pg_db(pg_sync_engine):
    """Per-test sync session — rolls back after each test for isolation."""
    connection = pg_sync_engine.connect()
    transaction = connection.begin()
    Session = sessionmaker(bind=connection)
    session = Session()

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest_asyncio.fixture
async def pg_async_db():
    """Per-test async session with its own engine — full isolation per test."""
    if not INTEGRATION_DB_URL:
        pytest.skip("INTEGRATION_DATABASE_URL not set")
    engine = create_async_engine(INTEGRATION_DB_URL, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False,
    )
    async with async_session() as session:
        yield session

    # Truncate all tables after each test for clean state
    async with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'TRUNCATE TABLE "{table.name}" CASCADE'))
    await engine.dispose()


# ---------------------------------------------------------------------------
# Redis fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def real_redis():
    """Per-test Redis connection — flushes the DB after each test."""
    if not INTEGRATION_REDIS_URL:
        pytest.skip("INTEGRATION_REDIS_URL not set")
    r = redis.Redis.from_url(INTEGRATION_REDIS_URL, decode_responses=True)
    r.ping()  # Fail fast if Redis is unreachable
    r.flushdb()  # Clean before test
    yield r
    r.flushdb()  # Clean after test
    r.close()
