"""Helpers for emitting execution events (append-only event sourcing).

Both sync (worker/scheduler) and async (API) variants are provided.
Events are gated behind the ``EVENT_SOURCING_ENABLED`` feature flag.
"""

from __future__ import annotations

import json

from db.models.execution_event import EventType, ExecutionEvent
from logging_config import get_logger
from utils.feature_flags import is_feature_enabled

logger = get_logger("event_service")


def emit_event_sync(
    db,
    execution_id: str,
    event_type: str | EventType,
    metadata: dict | None = None,
    redis=None,
) -> None:
    """Emit an execution event (synchronous, for worker/scheduler).

    No-ops silently if ``EVENT_SOURCING_ENABLED`` is disabled.
    """
    if not is_feature_enabled("EVENT_SOURCING_ENABLED", redis):
        return

    event = ExecutionEvent(
        execution_id=execution_id,
        event_type=str(event_type),
        metadata_json=json.dumps(metadata) if metadata else None,
    )
    db.add(event)
    # The caller is expected to commit as part of their transaction.


async def emit_event_async(
    db,
    execution_id: str,
    event_type: str | EventType,
    metadata: dict | None = None,
    redis=None,
) -> None:
    """Emit an execution event (async, for API layer).

    No-ops silently if ``EVENT_SOURCING_ENABLED`` is disabled.
    """
    if not is_feature_enabled("EVENT_SOURCING_ENABLED", redis):
        return

    event = ExecutionEvent(
        execution_id=execution_id,
        event_type=str(event_type),
        metadata_json=json.dumps(metadata) if metadata else None,
    )
    db.add(event)
    # The caller is expected to commit/flush as part of their transaction.
