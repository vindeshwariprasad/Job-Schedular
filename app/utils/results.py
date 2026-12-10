"""Job results: one bounded, JSON-safe representation for storage and webhooks."""

from __future__ import annotations

import json
import math
from typing import Any

import config

# Integers beyond this lose precision in JavaScript (Number.MAX_SAFE_INTEGER),
# so the UI would show a different number than the job produced.
_MAX_SAFE_INT = 2**53 - 1
_MAX_DEPTH = 20


def _json_safe(value: Any, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        return str(value)
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value if abs(value) <= _MAX_SAFE_INT else str(value)
    if isinstance(value, float):
        # NaN / Infinity are not valid JSON; Postgres would reject the row.
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in value]
    return str(value)


def serialize_result(value: Any, max_bytes: int | None = None) -> Any:
    """Return ``value`` as JSON-safe data no larger than ``max_bytes`` (UTF-8).

    Oversized results become ``{"truncated": True, "size_bytes": N, "preview": "..."}``
    so a huge API response can't bloat the executions table or a webhook.
    """
    if value is None:
        return None
    limit = config.RESULT_MAX_BYTES if max_bytes is None else max_bytes
    safe = _json_safe(value)
    encoded = json.dumps(safe, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) <= limit:
        return safe
    preview = encoded[: max(limit - 200, 0)].decode("utf-8", errors="ignore")
    return {"truncated": True, "size_bytes": len(encoded), "preview": preview}
