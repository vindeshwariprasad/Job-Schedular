"""Feature flag system backed by Redis.

Flags default to **enabled** (True). Disabling a flag stores ``"false"``
in Redis.  If Redis is unavailable the system **fails open** — features
continue to work as if the flag doesn't exist.

Usage::

    from utils.feature_flags import is_feature_enabled

    if is_feature_enabled("CANARY_ENABLED"):
        _inject_canary(redis)
"""

from __future__ import annotations

from logging_config import get_logger

logger = get_logger("feature_flags")

# ── Registry ──────────────────────────────────────────
# Every known flag with its default value.  Unknown flag names are
# rejected by the admin toggle endpoint.
FLAG_REGISTRY: dict[str, bool] = {
    "CANARY_ENABLED": True,
    "CIRCUIT_BREAKER_ENABLED": True,
    "BACKPRESSURE_ENABLED": True,
    "EVENT_SOURCING_ENABLED": True,
    "WEBHOOKS_ENABLED": True,  # placeholder for Step 19
}

REDIS_PREFIX = "feature:"


def _redis_key(flag_name: str) -> str:
    return f"{REDIS_PREFIX}{flag_name}"


def is_feature_enabled(flag_name: str, redis=None) -> bool:
    """Check whether *flag_name* is enabled.

    - Returns ``True`` (fail-open) if Redis is unreachable.
    - Returns the default from ``FLAG_REGISTRY`` if the key doesn't
      exist in Redis yet (i.e. never toggled).
    """
    default = FLAG_REGISTRY.get(flag_name, True)

    if redis is None:
        try:
            from queues.redis_client import redis_client
            redis = redis_client
        except Exception:
            return default

    try:
        value = redis.get(_redis_key(flag_name))
    except Exception as exc:
        logger.error("Redis error checking feature flag %s: %s", flag_name, exc)
        return default

    if value is None:
        return default

    # Redis stores strings: "true" / "false"
    if isinstance(value, bytes):
        value = value.decode("utf-8")

    return value.lower() != "false"


def set_feature_flag(flag_name: str, enabled: bool, redis=None) -> str | None:
    """Set *flag_name* to *enabled*.  Returns the old value string or None."""
    if redis is None:
        from queues.redis_client import redis_client
        redis = redis_client

    key = _redis_key(flag_name)
    old = redis.get(key)
    if isinstance(old, bytes):
        old = old.decode("utf-8")

    redis.set(key, "true" if enabled else "false")
    return old


def get_all_flags(redis=None) -> dict[str, bool]:
    """Return current state of every registered flag."""
    if redis is None:
        from queues.redis_client import redis_client
        redis = redis_client

    result: dict[str, bool] = {}
    for name, default in FLAG_REGISTRY.items():
        try:
            value = redis.get(_redis_key(name))
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            result[name] = default if value is None else (value.lower() != "false")
        except Exception:
            result[name] = default

    return result
