"""Token revocation: logout and admin revoke invalidate every older token.

Before: a JWT stayed valid for 24 h no matter what (a stolen token couldn't be
killed), and the WebSocket only checked the signature, so even a deleted
user's token could subscribe to live updates.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from auth import ALGORITHM, SECRET_KEY
from db.base import Base
from db.models.audit_log import AuditLog
from db.models.user import User
from db.session import get_db
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from tests.async_test_helpers import SyncToAsyncSessionWrapper
from tests.conftest import FakeRedis


@pytest.fixture
def db():
    """Thread-safe in-memory SQLite (TestClient runs the app in another thread)."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def client(db):
    from main import app

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(db)

    app.dependency_overrides[get_db] = override_get_db
    with patch("main.redis_client", FakeRedis()):
        yield TestClient(app)
    app.dependency_overrides.clear()


def register(client, name):
    r = client.post("/api/v1/auth/register", json={
        "username": name, "email": f"{name}@example.com", "password": "Revoke123"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"], r.json()["user"]["id"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class TestLogout:
    def test_logout_revokes_every_older_token(self, client):
        t1, _ = register(client, "alice")
        t2 = client.post("/api/v1/auth/login", json={"username": "alice", "password": "Revoke123"}).json()["access_token"]
        assert client.get("/api/v1/auth/me", headers=auth(t1)).status_code == 200

        assert client.post("/api/v1/auth/logout", headers=auth(t1)).status_code == 204

        for token in (t1, t2):  # every device's token, not just the caller's
            r = client.get("/api/v1/auth/me", headers=auth(token))
            assert r.status_code == 401
            assert r.json()["detail"]["error_code"] == "INVALID_TOKEN"
            assert "revoked" in r.json()["detail"]["message"]

    def test_logging_in_again_works_after_logout(self, client):
        t1, _ = register(client, "bob")
        client.post("/api/v1/auth/logout", headers=auth(t1))
        t3 = client.post("/api/v1/auth/login", json={"username": "bob", "password": "Revoke123"}).json()["access_token"]
        assert client.get("/api/v1/auth/me", headers=auth(t3)).status_code == 200

    def test_tokens_from_before_versions_existed_still_work_until_revoked(self, client):
        _, uid = register(client, "carol")
        legacy = jwt.encode({"sub": str(uid), "exp": datetime.now(UTC) + timedelta(hours=1)}, SECRET_KEY,
                            algorithm=ALGORITHM)  # no "tv" claim: issued before this feature
        assert client.get("/api/v1/auth/me", headers=auth(legacy)).status_code == 200
        client.post("/api/v1/auth/logout", headers=auth(legacy))
        assert client.get("/api/v1/auth/me", headers=auth(legacy)).status_code == 401

    def test_logout_requires_a_valid_token(self, client):
        assert client.post("/api/v1/auth/logout").status_code == 401


class TestAdminRevoke:
    def _make_admin(self, client, db, name):
        token, uid = register(client, name)
        db.query(User).filter_by(id=uid).update({"role": "ADMIN"})
        db.commit()
        return token, uid

    def test_admin_revokes_another_users_tokens_and_it_is_audited(self, client, db):
        admin_token, admin_id = self._make_admin(client, db, "root")
        victim_token, victim_id = register(client, "victim")

        r = client.post(f"/api/v1/admin/users/{victim_id}/revoke-tokens", headers=auth(admin_token))
        assert r.status_code == 204
        assert client.get("/api/v1/auth/me", headers=auth(victim_token)).status_code == 401
        assert client.get("/api/v1/auth/me", headers=auth(admin_token)).status_code == 200  # admin unaffected
        audit = db.query(AuditLog).filter_by(action="REVOKE_TOKENS").one()
        assert audit.user_id == admin_id and audit.resource_id == str(victim_id)

    def test_audit_records_the_client_behind_the_proxy(self, client, db, monkeypatch):
        """Behind nginx the TCP peer is nginx; the audit log must record the real client."""
        import config
        admin_token, _ = self._make_admin(client, db, "root3")
        _, victim_id = register(client, "victim3")
        monkeypatch.setattr(config, "TRUSTED_PROXY_COUNT", 1)
        headers = {**auth(admin_token), "X-Forwarded-For": "198.51.100.1, 203.0.113.9"}
        assert client.post(f"/api/v1/admin/users/{victim_id}/revoke-tokens", headers=headers).status_code == 204
        audit = db.query(AuditLog).filter_by(action="REVOKE_TOKENS", resource_id=str(victim_id)).one()
        assert audit.ip_address == "203.0.113.9"

    def test_normal_user_cannot_revoke(self, client):
        token, _ = register(client, "mallory")
        _, other = register(client, "target")
        r = client.post(f"/api/v1/admin/users/{other}/revoke-tokens", headers=auth(token))
        assert r.status_code == 403

    def test_unknown_user_is_404(self, client, db):
        admin_token, _ = self._make_admin(client, db, "root2")
        assert client.post("/api/v1/admin/users/99999/revoke-tokens", headers=auth(admin_token)).status_code == 404


class TestWebSocket:
    def test_valid_token_connects(self, client):
        token, _ = register(client, "wsok")
        with client.websocket_connect(f"/ws/executions?token={token}") as ws:
            assert ws is not None  # accepted

    def test_revoked_token_is_refused(self, client):
        token, _ = register(client, "wsrevoked")
        client.post("/api/v1/auth/logout", headers=auth(token))
        with pytest.raises(WebSocketDisconnect) as exc, \
                client.websocket_connect(f"/ws/executions?token={token}") as ws:
            ws.receive_text()
        assert exc.value.code == 4001

    def test_deleted_users_token_is_refused(self, client, db):
        token, uid = register(client, "wsgone")
        db.query(User).filter_by(id=uid).delete()
        db.commit()
        with pytest.raises(WebSocketDisconnect) as exc, \
                client.websocket_connect(f"/ws/executions?token={token}") as ws:
            ws.receive_text()
        assert exc.value.code == 4001
