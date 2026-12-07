"""Tests for feature flag system: registry, is_feature_enabled, set/get, admin endpoints."""

from unittest.mock import MagicMock, patch

import pytest
from utils.feature_flags import (
    FLAG_REGISTRY,
    REDIS_PREFIX,
    get_all_flags,
    is_feature_enabled,
    set_feature_flag,
)

from tests.conftest import FakeRedis

# ── Fixtures ─────────────────────────────────────

@pytest.fixture
def fake_redis():
    return FakeRedis()


# ── Registry ─────────────────────────────────────

class TestFlagRegistry:

    def test_expected_flags_present(self):
        expected = {
            "CANARY_ENABLED",
            "CIRCUIT_BREAKER_ENABLED",
            "BACKPRESSURE_ENABLED",
            "EVENT_SOURCING_ENABLED",
            "WEBHOOKS_ENABLED",
        }
        assert expected == set(FLAG_REGISTRY.keys())

    def test_all_defaults_are_true(self):
        for name, default in FLAG_REGISTRY.items():
            assert default is True, f"{name} should default to True"


# ── is_feature_enabled ───────────────────────────

class TestIsFeatureEnabled:

    def test_returns_default_when_not_set(self, fake_redis):
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is True

    def test_returns_false_when_disabled(self, fake_redis):
        fake_redis.set(f"{REDIS_PREFIX}CANARY_ENABLED", "false")
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is False

    def test_returns_true_when_enabled(self, fake_redis):
        fake_redis.set(f"{REDIS_PREFIX}CANARY_ENABLED", "true")
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is True

    def test_unknown_flag_defaults_to_true(self, fake_redis):
        assert is_feature_enabled("NONEXISTENT_FLAG", fake_redis) is True

    def test_fail_open_on_redis_error(self):
        broken_redis = MagicMock()
        broken_redis.get.side_effect = ConnectionError("Redis down")
        assert is_feature_enabled("CANARY_ENABLED", broken_redis) is True

    def test_handles_bytes_value(self, fake_redis):
        # Simulate real Redis returning bytes
        fake_redis._strings[f"{REDIS_PREFIX}CANARY_ENABLED"] = b"false"
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is False

    def test_handles_bytes_true(self, fake_redis):
        fake_redis._strings[f"{REDIS_PREFIX}CANARY_ENABLED"] = b"true"
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is True

    def test_case_insensitive_false(self, fake_redis):
        fake_redis.set(f"{REDIS_PREFIX}CANARY_ENABLED", "FALSE")
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is False

    def test_any_non_false_string_is_true(self, fake_redis):
        fake_redis.set(f"{REDIS_PREFIX}CANARY_ENABLED", "yes")
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is True


# ── set_feature_flag ─────────────────────────────

class TestSetFeatureFlag:

    def test_sets_flag_to_false(self, fake_redis):
        set_feature_flag("CANARY_ENABLED", False, fake_redis)
        assert fake_redis.get(f"{REDIS_PREFIX}CANARY_ENABLED") == "false"

    def test_sets_flag_to_true(self, fake_redis):
        set_feature_flag("CANARY_ENABLED", True, fake_redis)
        assert fake_redis.get(f"{REDIS_PREFIX}CANARY_ENABLED") == "true"

    def test_returns_old_value(self, fake_redis):
        fake_redis.set(f"{REDIS_PREFIX}CANARY_ENABLED", "true")
        old = set_feature_flag("CANARY_ENABLED", False, fake_redis)
        assert old == "true"

    def test_returns_none_when_not_set(self, fake_redis):
        old = set_feature_flag("CANARY_ENABLED", True, fake_redis)
        assert old is None

    def test_roundtrip(self, fake_redis):
        set_feature_flag("CIRCUIT_BREAKER_ENABLED", False, fake_redis)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", fake_redis) is False
        set_feature_flag("CIRCUIT_BREAKER_ENABLED", True, fake_redis)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", fake_redis) is True


# ── get_all_flags ────────────────────────────────

class TestGetAllFlags:

    def test_returns_all_registered_flags(self, fake_redis):
        result = get_all_flags(fake_redis)
        assert set(result.keys()) == set(FLAG_REGISTRY.keys())

    def test_defaults_when_nothing_set(self, fake_redis):
        result = get_all_flags(fake_redis)
        for _name, value in result.items():
            assert value is True

    def test_reflects_overrides(self, fake_redis):
        set_feature_flag("CANARY_ENABLED", False, fake_redis)
        set_feature_flag("BACKPRESSURE_ENABLED", False, fake_redis)
        result = get_all_flags(fake_redis)
        assert result["CANARY_ENABLED"] is False
        assert result["BACKPRESSURE_ENABLED"] is False
        assert result["CIRCUIT_BREAKER_ENABLED"] is True

    def test_handles_redis_error_per_flag(self):
        """If Redis fails for one flag, that flag returns its default."""
        broken_redis = MagicMock()
        broken_redis.get.side_effect = ConnectionError("Redis down")
        result = get_all_flags(broken_redis)
        # All flags should return their defaults
        for name, value in result.items():
            assert value == FLAG_REGISTRY[name]


# ── Feature flag gating integration ──────────────

class TestFeatureFlagGating:

    def test_circuit_breaker_gated(self, fake_redis):
        """When CIRCUIT_BREAKER_ENABLED is false, feature should be skipped."""
        set_feature_flag("CIRCUIT_BREAKER_ENABLED", False, fake_redis)
        assert is_feature_enabled("CIRCUIT_BREAKER_ENABLED", fake_redis) is False

    def test_backpressure_gated(self, fake_redis):
        set_feature_flag("BACKPRESSURE_ENABLED", False, fake_redis)
        assert is_feature_enabled("BACKPRESSURE_ENABLED", fake_redis) is False

    def test_canary_gated(self, fake_redis):
        set_feature_flag("CANARY_ENABLED", False, fake_redis)
        assert is_feature_enabled("CANARY_ENABLED", fake_redis) is False


# ── Admin features endpoint (integration) ────────

class TestAdminFeaturesEndpoint:

    @pytest.fixture
    def _app_parts(self):
        import asyncio

        from db.session import get_db
        from main import app
        from sqlalchemy.ext.asyncio import (
            AsyncSession,
            async_sessionmaker,
            create_async_engine,
        )
        from sqlalchemy.pool import StaticPool

        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        loop = asyncio.new_event_loop()
        loop.run_until_complete(_async_create_tables(engine))

        async_session = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False,
        )

        async def override_get_db():
            async with async_session() as session:
                yield session

        app.dependency_overrides[get_db] = override_get_db
        fake_redis = FakeRedis()
        with patch("main.redis_client", fake_redis), \
             patch("queues.redis_client.redis_client", fake_redis):
            from fastapi.testclient import TestClient
            c = TestClient(app)
            yield c, app
        app.dependency_overrides.clear()
        loop.run_until_complete(engine.dispose())
        loop.close()

    @pytest.fixture
    def client(self, _app_parts):
        return _app_parts[0]

    def _make_admin(self):
        from db.models.user import User
        admin = MagicMock(spec=User)
        admin.id = 1
        admin.role = "ADMIN"
        return admin

    def test_list_features_requires_admin(self, client):
        resp = client.post("/api/v1/auth/register", json={
            "username": "regular",
            "email": "regular@t.com",
            "password": "TestPass1",
        })
        token = resp.json()["access_token"]
        resp = client.get(
            "/api/v1/admin/features",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 403

    def test_list_features_as_admin(self, _app_parts):
        client, app = _app_parts
        from auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: self._make_admin()
        resp = client.get(
            "/api/v1/admin/features",
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 200
        assert "flags" in resp.json()

    def test_toggle_unknown_flag_404(self, _app_parts):
        client, app = _app_parts
        from auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: self._make_admin()
        resp = client.patch(
            "/api/v1/admin/features/NONEXISTENT_FLAG",
            json={"enabled": False},
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 404

    def test_toggle_flag_as_admin(self, _app_parts):
        client, app = _app_parts
        from auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: self._make_admin()
        resp = client.patch(
            "/api/v1/admin/features/CANARY_ENABLED",
            json={"enabled": False},
            headers={"Authorization": "Bearer fake"},
        )
        del app.dependency_overrides[get_current_user]

        assert resp.status_code == 200
        assert resp.json()["flag"] == "CANARY_ENABLED"
        assert resp.json()["enabled"] is False

    def test_unauthenticated_gets_401_or_403(self, client):
        resp = client.get("/api/v1/admin/features")
        assert resp.status_code in (401, 403)


async def _async_create_tables(engine):
    async with engine.begin() as conn:
        from db.base import Base
        await conn.run_sync(Base.metadata.create_all)
