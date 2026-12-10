"""Structured error codes for all API error responses.

Every HTTP error returned by the API includes a machine-readable ``error_code``
from the :class:`ErrorCode` enum, plus a human-readable ``message``.

Usage::

    from errors import ErrorCode, api_error

    raise api_error(ErrorCode.JOB_NOT_FOUND, status_code=404)
    raise api_error(ErrorCode.DEPENDENCY_NOT_FOUND, status_code=404,
                    message=f"Parent job {pid} not found")
"""

from __future__ import annotations

from enum import StrEnum

from fastapi import HTTPException


class ErrorCode(StrEnum):
    """Machine-readable error codes returned in API error responses."""

    # ── Authentication ────────────────────────
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    INVALID_TOKEN = "INVALID_TOKEN"
    USER_NOT_FOUND = "USER_NOT_FOUND"
    INSUFFICIENT_PERMISSIONS = "INSUFFICIENT_PERMISSIONS"
    USERNAME_TAKEN = "USERNAME_TAKEN"
    EMAIL_TAKEN = "EMAIL_TAKEN"

    # ── Jobs ──────────────────────────────────
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    JOB_FORBIDDEN = "JOB_FORBIDDEN"

    # ── Dependencies ──────────────────────────
    TOO_MANY_DEPENDENCIES = "TOO_MANY_DEPENDENCIES"
    DUPLICATE_DEPENDENCIES = "DUPLICATE_DEPENDENCIES"
    DEPENDENCY_NOT_FOUND = "DEPENDENCY_NOT_FOUND"
    DEPENDENCY_FORBIDDEN = "DEPENDENCY_FORBIDDEN"
    CIRCULAR_DEPENDENCY = "CIRCULAR_DEPENDENCY"

    # ── Schedules ─────────────────────────────
    SCHEDULE_NOT_FOUND = "SCHEDULE_NOT_FOUND"
    SCHEDULE_EXISTS = "SCHEDULE_EXISTS"
    SCHEDULE_COMPLETED = "SCHEDULE_COMPLETED"
    SCHEDULE_NOT_PAUSED = "SCHEDULE_NOT_PAUSED"
    INVALID_CRON = "INVALID_CRON"

    # ── Idempotency ───────────────────────────
    IDEMPOTENCY_KEY_TOO_LONG = "IDEMPOTENCY_KEY_TOO_LONG"
    IDEMPOTENCY_PAYLOAD_MISMATCH = "IDEMPOTENCY_PAYLOAD_MISMATCH"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"

    # ── Executions / DLQ ──────────────────────
    EXECUTION_NOT_FOUND = "EXECUTION_NOT_FOUND"
    EXECUTION_FORBIDDEN = "EXECUTION_FORBIDDEN"

    # ── Admin ─────────────────────────────────
    UNKNOWN_FEATURE_FLAG = "UNKNOWN_FEATURE_FLAG"
    CANNOT_CHANGE_OWN_ROLE = "CANNOT_CHANGE_OWN_ROLE"

    # ── Pagination ────────────────────────────
    INVALID_CURSOR = "INVALID_CURSOR"

    # ── Rate Limiting / Infrastructure ────────
    RATE_LIMITED = "RATE_LIMITED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    WORKER_METRICS_UNAVAILABLE = "WORKER_METRICS_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# ── Default human-readable messages per code ──
_DEFAULT_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.INVALID_CREDENTIALS: "Invalid username or password",
    ErrorCode.INVALID_TOKEN: "Invalid or expired token",
    ErrorCode.USER_NOT_FOUND: "User not found",
    ErrorCode.INSUFFICIENT_PERMISSIONS: "Insufficient permissions",
    ErrorCode.USERNAME_TAKEN: "Username already taken",
    ErrorCode.EMAIL_TAKEN: "Email already registered",
    ErrorCode.JOB_NOT_FOUND: "Job not found",
    ErrorCode.JOB_FORBIDDEN: "Not authorized to access this job",
    ErrorCode.TOO_MANY_DEPENDENCIES: "Too many dependencies",
    ErrorCode.DUPLICATE_DEPENDENCIES: "Duplicate parent job IDs",
    ErrorCode.DEPENDENCY_NOT_FOUND: "Parent job not found",
    ErrorCode.DEPENDENCY_FORBIDDEN: "Cannot depend on another user's job",
    ErrorCode.CIRCULAR_DEPENDENCY: "Adding this dependency would create a cycle",
    ErrorCode.SCHEDULE_NOT_FOUND: "Schedule not found",
    ErrorCode.SCHEDULE_EXISTS: "Schedule already exists for this job",
    ErrorCode.SCHEDULE_COMPLETED: "Schedule already completed its max runs",
    ErrorCode.SCHEDULE_NOT_PAUSED: "Schedule is not paused",
    ErrorCode.INVALID_CRON: "Invalid cron expression",
    ErrorCode.IDEMPOTENCY_KEY_TOO_LONG: "Idempotency key exceeds maximum length",
    ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH: "Idempotency-Key was used with a different request body",
    ErrorCode.IDEMPOTENCY_IN_PROGRESS: "A request with this key is already being processed",
    ErrorCode.EXECUTION_NOT_FOUND: "Execution not found",
    ErrorCode.EXECUTION_FORBIDDEN: "Not authorized to view this execution",
    ErrorCode.UNKNOWN_FEATURE_FLAG: "Unknown feature flag",
    ErrorCode.CANNOT_CHANGE_OWN_ROLE: "Cannot change your own role",
    ErrorCode.INVALID_CURSOR: "Invalid pagination cursor",
    ErrorCode.RATE_LIMITED: "Too many requests. Please try again later.",
    ErrorCode.SERVICE_UNAVAILABLE: "Rate limiting service temporarily unavailable.",
    ErrorCode.WORKER_METRICS_UNAVAILABLE: "Worker metrics are temporarily unavailable.",
    ErrorCode.INTERNAL_ERROR: "Internal server error",
}


def api_error(
    code: ErrorCode,
    *,
    status_code: int,
    message: str | None = None,
    extra: dict[str, object] | None = None,
) -> HTTPException:
    """Build an :class:`HTTPException` with a structured error body.

    Parameters
    ----------
    code:
        Machine-readable error code from :class:`ErrorCode`.
    status_code:
        HTTP status code (e.g. 404, 409, 422).
    message:
        Optional human-readable override. Falls back to the default
        message for *code*.
    extra:
        Optional additional fields for the body (e.g. which cron field is
        invalid). They cannot override ``error_code`` or ``message``.
    """
    detail: dict[str, object] = dict(extra or {})
    detail["error_code"] = str(code)
    detail["message"] = message or _DEFAULT_MESSAGES.get(code, str(code))
    return HTTPException(status_code=status_code, detail=detail)
