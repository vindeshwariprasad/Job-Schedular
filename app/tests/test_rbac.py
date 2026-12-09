"""Tests for RBAC: role model, role_gte helper, require_role dependency, admin promotion, admin endpoints."""

from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from auth import (
    create_access_token,
    get_current_user,
    hash_password,
    promote_admin_on_startup,
    require_role,
)
from db.base import Base
from db.models.user import User, UserRole, role_gte
from fastapi import HTTPException
from schemas.auth import RoleUpdate
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# ── Fixtures ─────────────────────────────────────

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


async def _create_user(db, *, user_id=1, role="USER", email="user@example.com", username="testuser"):
    user = User(
        id=user_id,
        username=username,
        email=email,
        hashed_password=hash_password("TestPass123"),
        role=role,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


# ── UserRole enum ────────────────────────────────

class TestUserRole:

    def test_values(self):
        assert UserRole.ADMIN == "ADMIN"
        assert UserRole.USER == "USER"
        assert UserRole.VIEWER == "VIEWER"

    def test_is_str_enum(self):
        assert isinstance(UserRole.ADMIN, str)

    def test_from_string(self):
        assert UserRole("ADMIN") is UserRole.ADMIN

    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            UserRole("SUPERADMIN")


# ── role_gte helper ──────────────────────────────

class TestRoleGte:

    def test_admin_gte_admin(self):
        assert role_gte("ADMIN", "ADMIN") is True

    def test_admin_gte_user(self):
        assert role_gte("ADMIN", "USER") is True

    def test_admin_gte_viewer(self):
        assert role_gte("ADMIN", "VIEWER") is True

    def test_user_gte_user(self):
        assert role_gte("USER", "USER") is True

    def test_user_gte_viewer(self):
        assert role_gte("USER", "VIEWER") is True

    def test_user_not_gte_admin(self):
        assert role_gte("USER", "ADMIN") is False

    def test_viewer_gte_viewer(self):
        assert role_gte("VIEWER", "VIEWER") is True

    def test_viewer_not_gte_user(self):
        assert role_gte("VIEWER", "USER") is False

    def test_viewer_not_gte_admin(self):
        assert role_gte("VIEWER", "ADMIN") is False

    def test_accepts_enum_values(self):
        assert role_gte(UserRole.ADMIN, UserRole.USER) is True

    def test_mixed_string_and_enum(self):
        assert role_gte("ADMIN", UserRole.VIEWER) is True
        assert role_gte(UserRole.VIEWER, "ADMIN") is False


# ── require_role dependency ──────────────────────

class TestRequireRole:

    async def test_admin_passes_admin_check(self, async_db):
        user = await _create_user(async_db, role="ADMIN")
        token = create_access_token({"sub": str(user.id)})
        credentials = MagicMock()
        credentials.credentials = token

        dep = require_role("ADMIN")
        result = await dep(current_user=user)
        assert result.id == user.id

    async def test_user_passes_user_check(self, async_db):
        user = await _create_user(async_db, role="USER")
        dep = require_role("USER")
        result = await dep(current_user=user)
        assert result.id == user.id

    async def test_admin_passes_user_check(self, async_db):
        user = await _create_user(async_db, role="ADMIN")
        dep = require_role("USER")
        result = await dep(current_user=user)
        assert result.id == user.id

    async def test_viewer_fails_user_check(self, async_db):
        user = await _create_user(async_db, role="VIEWER")
        dep = require_role("USER")
        with pytest.raises(HTTPException) as exc_info:
            await dep(current_user=user)
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["error_code"] == "INSUFFICIENT_PERMISSIONS"

    async def test_user_fails_admin_check(self, async_db):
        user = await _create_user(async_db, role="USER")
        dep = require_role("ADMIN")
        with pytest.raises(HTTPException) as exc_info:
            await dep(current_user=user)
        assert exc_info.value.status_code == 403

    async def test_viewer_fails_admin_check(self, async_db):
        user = await _create_user(async_db, role="VIEWER")
        dep = require_role("ADMIN")
        with pytest.raises(HTTPException) as exc_info:
            await dep(current_user=user)
        assert exc_info.value.status_code == 403

    async def test_viewer_passes_viewer_check(self, async_db):
        user = await _create_user(async_db, role="VIEWER")
        dep = require_role("VIEWER")
        result = await dep(current_user=user)
        assert result.id == user.id


# ── promote_admin_on_startup ─────────────────────

class TestPromoteAdminOnStartup:

    async def test_promotes_existing_user(self, async_db):
        user = await _create_user(async_db, role="USER", email="admin@test.com")
        with patch("config.ADMIN_EMAIL", "admin@test.com"):
            await promote_admin_on_startup(async_db)

        await async_db.refresh(user)
        assert user.role == "ADMIN"

    async def test_no_op_when_already_admin(self, async_db):
        user = await _create_user(async_db, role="ADMIN", email="admin@test.com")
        with patch("config.ADMIN_EMAIL", "admin@test.com"):
            await promote_admin_on_startup(async_db)

        await async_db.refresh(user)
        assert user.role == "ADMIN"

    async def test_no_op_when_email_not_set(self, async_db):
        user = await _create_user(async_db, role="USER", email="user@test.com")
        with patch("config.ADMIN_EMAIL", None):
            await promote_admin_on_startup(async_db)

        await async_db.refresh(user)
        assert user.role == "USER"

    async def test_no_op_when_user_not_found(self, async_db):
        with patch("config.ADMIN_EMAIL", "nonexistent@test.com"):
            # Should not raise
            await promote_admin_on_startup(async_db)


# ── User model defaults ─────────────────────────

class TestUserModelRole:

    async def test_default_role_is_user(self, async_db):
        user = User(
            username="newuser",
            email="new@example.com",
            hashed_password=hash_password("TestPass123"),
        )
        async_db.add(user)
        await async_db.commit()
        await async_db.refresh(user)
        assert user.role == "USER"

    async def test_role_persists_after_update(self, async_db):
        user = await _create_user(async_db, role="USER")
        user.role = "ADMIN"
        await async_db.commit()
        await async_db.refresh(user)
        assert user.role == "ADMIN"


# ── RoleUpdate schema ────────────────────────────

class TestRoleUpdateSchema:

    def test_valid_admin(self):
        ru = RoleUpdate(role="ADMIN")
        assert ru.role == "ADMIN"

    def test_valid_user(self):
        ru = RoleUpdate(role="USER")
        assert ru.role == "USER"

    def test_valid_viewer(self):
        ru = RoleUpdate(role="VIEWER")
        assert ru.role == "VIEWER"

    def test_invalid_role_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            RoleUpdate(role="SUPERADMIN")

    def test_lowercase_rejected(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            RoleUpdate(role="admin")


# ── Admin user role endpoint (integration) ───────

class TestAdminUsersEndpoint:

    @pytest.fixture
    def _app_parts(self):
        """Set up app with in-memory DB and return (client, app, async_session, loop)."""
        import asyncio

        from db.session import get_db
        from main import app

        from tests.conftest import FakeRedis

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
            yield c, app
        app.dependency_overrides.clear()
        loop.run_until_complete(engine.dispose())
        loop.close()

    @pytest.fixture
    def client(self, _app_parts):
        return _app_parts[0]

    def _make_admin_user(self, user_id=1):
        u = MagicMock(spec=User)
        u.id = user_id
        u.role = "ADMIN"
        return u

    def test_admin_can_change_user_role(self, _app_parts):
        client, app = _app_parts

        # Register target user
        target_resp = client.post("/api/v1/auth/register", json={
            "username": "target",
            "email": "target@t.com",
            "password": "TestPass1",
        })
        target_id = target_resp.json()["user"]["id"]

        # Override get_current_user to return an ADMIN
        admin_user = self._make_admin_user(user_id=9999)
        app.dependency_overrides[get_current_user] = lambda: admin_user

        resp = client.patch(
            f"/api/v1/admin/users/{target_id}/role",
            json={"role": "VIEWER"},
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 200
        assert resp.json()["role"] == "VIEWER"

    def test_cannot_change_own_role(self, _app_parts):
        client, app = _app_parts

        resp = client.post("/api/v1/auth/register", json={
            "username": "admin1",
            "email": "admin@t.com",
            "password": "TestPass1",
        })
        admin_id = resp.json()["user"]["id"]

        admin_user = self._make_admin_user(user_id=admin_id)
        app.dependency_overrides[get_current_user] = lambda: admin_user

        resp = client.patch(
            f"/api/v1/admin/users/{admin_id}/role",
            json={"role": "USER"},
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 400
        assert resp.json()["detail"]["error_code"] == "CANNOT_CHANGE_OWN_ROLE"

    def test_non_admin_gets_403(self, client):
        resp = client.post("/api/v1/auth/register", json={
            "username": "regular",
            "email": "regular@t.com",
            "password": "TestPass1",
        })
        token = resp.json()["access_token"]

        resp = client.patch(
            "/api/v1/admin/users/999/role",
            json={"role": "ADMIN"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_nonexistent_user_404(self, _app_parts):
        client, app = _app_parts

        admin_user = self._make_admin_user(user_id=9999)
        app.dependency_overrides[get_current_user] = lambda: admin_user

        resp = client.patch(
            "/api/v1/admin/users/99999/role",
            json={"role": "VIEWER"},
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 404


async def _async_create_tables(engine):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
