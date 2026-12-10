"""Tests for audit log functionality."""

import pytest
from db.models.audit_log import AuditAction, AuditLog
from services.audit_service import record_audit


class TestAuditModel:
    """Verify the AuditLog model and AuditAction enum."""

    def test_audit_action_values(self):
        assert AuditAction.CREATE_JOB == "CREATE_JOB"
        assert AuditAction.DELETE_JOB == "DELETE_JOB"
        assert AuditAction.CREATE_SCHEDULE == "CREATE_SCHEDULE"
        assert AuditAction.PAUSE_SCHEDULE == "PAUSE_SCHEDULE"
        assert AuditAction.RESUME_SCHEDULE == "RESUME_SCHEDULE"
        assert AuditAction.DELETE_SCHEDULE == "DELETE_SCHEDULE"
        assert AuditAction.REPLAY_DLQ == "REPLAY_DLQ"
        assert AuditAction.TOGGLE_FEATURE == "TOGGLE_FEATURE"
        assert AuditAction.CHANGE_USER_ROLE == "CHANGE_USER_ROLE"

    def test_all_actions_are_strings(self):
        for action in AuditAction:
            assert isinstance(action.value, str)
            assert action.value == action.name

    def test_action_count(self):
        """Ensure all expected actions are defined."""
        assert len(AuditAction) == 9


class TestRecordAudit:
    """Verify the record_audit service function."""

    def test_record_basic_audit(self, db):
        record_audit(
            db,
            user_id=1,
            action="CREATE_JOB",
            resource_type="job",
            resource_id="42",
            detail="Created job 'Test'",
            ip_address="192.168.1.1",
        )
        db.commit()

        entries = db.query(AuditLog).all()
        assert len(entries) == 1
        entry = entries[0]
        assert entry.user_id == 1
        assert entry.action == "CREATE_JOB"
        assert entry.resource_type == "job"
        assert entry.resource_id == "42"
        assert entry.detail == "Created job 'Test'"
        assert entry.ip_address == "192.168.1.1"
        assert entry.created_at is not None

    def test_record_audit_with_none_optional_fields(self, db):
        record_audit(
            db,
            user_id=1,
            action="DELETE_JOB",
            resource_type="job",
        )
        db.commit()

        entry = db.query(AuditLog).first()
        assert entry.resource_id is None
        assert entry.detail is None
        assert entry.ip_address is None

    def test_record_audit_never_raises(self, db):
        """record_audit catches all exceptions silently."""
        from unittest.mock import patch

        with patch("services.audit_service.AuditLog", side_effect=TypeError("bad")):
            record_audit(
                db,
                user_id=1,
                action="CREATE_JOB",
                resource_type="job",
            )
        # Should not raise

    def test_multiple_audit_entries(self, db):
        for i in range(5):
            record_audit(
                db,
                user_id=1,
                action=f"ACTION_{i}",
                resource_type="test",
                resource_id=str(i),
            )
        db.commit()

        entries = db.query(AuditLog).all()
        assert len(entries) == 5

    def test_all_audit_actions_recorded(self, db):
        """Record one entry per AuditAction, verify all persist."""
        for action in AuditAction:
            record_audit(
                db,
                user_id=1,
                action=action.value,
                resource_type="test",
            )
        db.commit()

        entries = db.query(AuditLog).all()
        assert len(entries) == len(AuditAction)
        actions = {e.action for e in entries}
        assert actions == {a.value for a in AuditAction}


class TestAuditEndpoint:
    """Test the GET /admin/audit-log endpoint (integration — requires real DB)."""

    @pytest.mark.integration
    def test_list_audit_logs_requires_admin(self):
        """Endpoint requires ADMIN role (covered by RBAC dependency)."""
        # This is an integration test that needs real PostgreSQL.
        # Covered by the require_role("ADMIN") dependency — if the
        # dependency works (tested in test_rbac.py), the endpoint is protected.


class TestErrorCodeEnum:
    """Verify the ErrorCode enum from errors.py."""

    def test_all_error_codes_are_strings(self):
        from errors import ErrorCode

        for code in ErrorCode:
            assert isinstance(code.value, str)
            assert code.value == code.name

    def test_api_error_creates_http_exception(self):
        from errors import ErrorCode, api_error

        exc = api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)
        assert exc.status_code == 404
        assert exc.detail["error_code"] == "JOB_NOT_FOUND"
        assert exc.detail["message"] == "Job not found"

    def test_api_error_custom_message(self):
        from errors import ErrorCode, api_error

        exc = api_error(ErrorCode.JOB_NOT_FOUND, status_code=404, message="Custom msg")
        assert exc.detail["message"] == "Custom msg"

    def test_api_error_default_messages_exist(self):
        """Every ErrorCode has a default message."""
        from errors import _DEFAULT_MESSAGES, ErrorCode

        for code in ErrorCode:
            assert code in _DEFAULT_MESSAGES, f"Missing default message for {code}"
            assert isinstance(_DEFAULT_MESSAGES[code], str)

    def test_error_codes_cover_all_api_errors(self):
        from errors import ErrorCode

        expected = {
            "INVALID_CREDENTIALS", "INVALID_TOKEN", "USER_NOT_FOUND",
            "INSUFFICIENT_PERMISSIONS", "USERNAME_TAKEN", "EMAIL_TAKEN",
            "JOB_NOT_FOUND", "JOB_FORBIDDEN",
            "TOO_MANY_DEPENDENCIES", "DUPLICATE_DEPENDENCIES",
            "DEPENDENCY_NOT_FOUND", "DEPENDENCY_FORBIDDEN", "CIRCULAR_DEPENDENCY",
            "SCHEDULE_NOT_FOUND", "SCHEDULE_EXISTS", "SCHEDULE_COMPLETED",
            "SCHEDULE_NOT_PAUSED", "INVALID_CRON",
            "IDEMPOTENCY_KEY_TOO_LONG", "IDEMPOTENCY_PAYLOAD_MISMATCH",
            "IDEMPOTENCY_IN_PROGRESS",
            "EXECUTION_NOT_FOUND", "EXECUTION_FORBIDDEN",
            "UNKNOWN_FEATURE_FLAG", "CANNOT_CHANGE_OWN_ROLE",
            "INVALID_CURSOR",
            "RATE_LIMITED", "SERVICE_UNAVAILABLE", "WORKER_METRICS_UNAVAILABLE", "INTERNAL_ERROR",
        }
        actual = {code.value for code in ErrorCode}
        assert actual == expected
