"""Tests for event sourcing: ExecutionEvent model, event_service, events API endpoint."""

import json
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from db.base import Base
from db.models.execution import Execution, ExecutionStatus
from db.models.execution_event import EventType, ExecutionEvent
from db.models.job import Job
from db.models.user import User
from services.event_service import emit_event_async, emit_event_sync
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from tests.conftest import FakeRedis

# ── Fixtures ─────────────────────────────────────

@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest_asyncio.fixture
async def async_db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False,
    )

    async with async_session() as session:
        yield session

    await engine.dispose()


@pytest.fixture
def fake_redis():
    return FakeRedis()


# ── EventType enum ──────────────────────────────

class TestEventType:

    def test_all_event_types_present(self):
        expected = {
            "CREATED", "STARTED", "SUCCEEDED", "FAILED",
            "RETRYING", "RATE_LIMITED", "BLOCKED", "DLQ", "REPLAYED", "RECOVERED",
            "WEBHOOK_SENT", "WEBHOOK_FAILED",
        }
        assert expected == {e.value for e in EventType}

    def test_is_str_enum(self):
        assert isinstance(EventType.CREATED, str)
        assert str(EventType.CREATED) == "CREATED"


# ── ExecutionEvent model ─────────────────────────

class TestExecutionEventModel:

    def test_create_event(self, db):
        event = ExecutionEvent(
            execution_id="abc-123",
            event_type="CREATED",
            metadata_json=json.dumps({"job_id": 1}),
        )
        db.add(event)
        db.commit()

        result = db.query(ExecutionEvent).first()
        assert result is not None
        assert result.execution_id == "abc-123"
        assert result.event_type == "CREATED"
        assert json.loads(result.metadata_json) == {"job_id": 1}

    def test_nullable_metadata(self, db):
        event = ExecutionEvent(
            execution_id="abc-123",
            event_type="STARTED",
        )
        db.add(event)
        db.commit()

        result = db.query(ExecutionEvent).first()
        assert result.metadata_json is None

    def test_multiple_events_per_execution(self, db):
        for etype in ["CREATED", "STARTED", "SUCCEEDED"]:
            db.add(ExecutionEvent(execution_id="abc-123", event_type=etype))
        db.commit()

        events = db.query(ExecutionEvent).filter_by(execution_id="abc-123").all()
        assert len(events) == 3


# ── emit_event_sync ──────────────────────────────

class TestEmitEventSync:

    def test_creates_event_when_enabled(self, db, fake_redis):
        # Flag is enabled by default
        emit_event_sync(db, "exec-1", "CREATED", {"job_id": 1}, fake_redis)
        db.commit()

        events = db.query(ExecutionEvent).all()
        assert len(events) == 1
        assert events[0].execution_id == "exec-1"
        assert events[0].event_type == "CREATED"
        assert json.loads(events[0].metadata_json) == {"job_id": 1}

    def test_no_op_when_disabled(self, db, fake_redis):
        fake_redis.set("feature:EVENT_SOURCING_ENABLED", "false")
        emit_event_sync(db, "exec-1", "CREATED", {"job_id": 1}, fake_redis)
        db.commit()

        events = db.query(ExecutionEvent).all()
        assert len(events) == 0

    def test_handles_none_metadata(self, db, fake_redis):
        emit_event_sync(db, "exec-1", "STARTED", None, fake_redis)
        db.commit()

        event = db.query(ExecutionEvent).first()
        assert event.metadata_json is None

    def test_accepts_enum_event_type(self, db, fake_redis):
        emit_event_sync(db, "exec-1", EventType.FAILED, {"error": "timeout"}, fake_redis)
        db.commit()

        event = db.query(ExecutionEvent).first()
        assert event.event_type == "FAILED"


# ── emit_event_async ─────────────────────────────

class TestEmitEventAsync:

    async def test_creates_event_when_enabled(self, async_db, fake_redis):
        await emit_event_async(async_db, "exec-1", "CREATED", {"job_id": 1}, fake_redis)
        await async_db.commit()

        result = await async_db.execute(
            ExecutionEvent.__table__.select().where(ExecutionEvent.execution_id == "exec-1")
        )
        events = result.fetchall()
        assert len(events) == 1

    async def test_no_op_when_disabled(self, async_db, fake_redis):
        fake_redis.set("feature:EVENT_SOURCING_ENABLED", "false")
        await emit_event_async(async_db, "exec-1", "CREATED", {"job_id": 1}, fake_redis)
        await async_db.commit()

        result = await async_db.execute(
            ExecutionEvent.__table__.select().where(ExecutionEvent.execution_id == "exec-1")
        )
        events = result.fetchall()
        assert len(events) == 0


# ── Events API endpoint (integration) ────────────

class TestEventsEndpoint:

    @pytest.fixture
    def _app_parts(self):
        import asyncio

        from db.session import get_db
        from main import app

        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        loop = asyncio.new_event_loop()
        loop.run_until_complete(_async_create_tables(engine))

        _async_session = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False,
        )

        async def override_get_db():
            async with _async_session() as session:
                yield session

        app.dependency_overrides[get_db] = override_get_db
        with patch("main.redis_client", FakeRedis()):
            from fastapi.testclient import TestClient
            c = TestClient(app)
            yield c, app, _async_session, loop
        app.dependency_overrides.clear()
        loop.run_until_complete(engine.dispose())
        loop.close()

    def _seed_data(self, loop, async_session):
        """Create a user, job, execution, and events in the test DB."""
        from auth import hash_password

        async def _seed():
            async with async_session() as db:
                user = User(id=1, username="testuser", email="test@t.com", hashed_password=hash_password("TestPass1"), role="USER")
                db.add(user)
                await db.commit()

                job = Job(id=1, user_id=1, name="Test Job", task_type="math", payload={"expression": "1+1"}, rate_limit_per_min=60, is_active=True)
                db.add(job)
                await db.commit()

                execution = Execution(id=1, job_id=1, execution_id="exec-abc", status=ExecutionStatus.SUCCESS, attempt=1)
                db.add(execution)
                await db.commit()

                for etype in ["CREATED", "STARTED", "SUCCEEDED"]:
                    db.add(ExecutionEvent(execution_id="exec-abc", event_type=etype, metadata_json=json.dumps({"job_id": 1})))
                await db.commit()

        loop.run_until_complete(_seed())

    def test_get_events_for_own_execution(self, _app_parts):
        client, app, async_session, loop = _app_parts
        self._seed_data(loop, async_session)

        from auth import get_current_user
        user = MagicMock(spec=User)
        user.id = 1
        user.role = "USER"
        app.dependency_overrides[get_current_user] = lambda: user

        resp = client.get(
            "/api/v1/admin/dlq/executions/exec-abc/events",
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 200
        data = resp.json()
        assert data["execution_id"] == "exec-abc"
        assert len(data["events"]) == 3
        assert data["events"][0]["event_type"] == "CREATED"

    def test_nonexistent_execution_404(self, _app_parts):
        client, app, _, _ = _app_parts
        from auth import get_current_user
        user = MagicMock(spec=User)
        user.id = 1
        user.role = "ADMIN"
        app.dependency_overrides[get_current_user] = lambda: user

        resp = client.get(
            "/api/v1/admin/dlq/executions/nonexistent/events",
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 404

    def test_other_user_gets_403(self, _app_parts):
        client, app, async_session, loop = _app_parts
        self._seed_data(loop, async_session)

        from auth import get_current_user
        other_user = MagicMock(spec=User)
        other_user.id = 999
        other_user.role = "USER"
        app.dependency_overrides[get_current_user] = lambda: other_user

        resp = client.get(
            "/api/v1/admin/dlq/executions/exec-abc/events",
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 403

    def test_admin_can_view_any_execution(self, _app_parts):
        client, app, async_session, loop = _app_parts
        self._seed_data(loop, async_session)

        from auth import get_current_user
        admin = MagicMock(spec=User)
        admin.id = 999
        admin.role = "ADMIN"
        app.dependency_overrides[get_current_user] = lambda: admin

        resp = client.get(
            "/api/v1/admin/dlq/executions/exec-abc/events",
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 200
        assert len(resp.json()["events"]) == 3


async def _async_create_tables(engine):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
