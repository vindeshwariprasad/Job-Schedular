import time
import uuid
from dataclasses import dataclass

from redis import Redis


def is_rate_limited(
    redis: Redis,
    key: str,
    limit: int,
    window_seconds: int,
) -> bool:
    """
    Sliding window rate limiter using sorted sets.

    Pipeline order: ZADD-first, then ZCARD — count always includes the
    current request so concurrent requests cannot over-admit.
    """
    if limit <= 0:
        return False

    current = int(time.time())
    bucket = f"rate_limit:{key}"
    member = f"{current}:{uuid.uuid4().hex[:8]}"

    pipe = redis.pipeline()
    pipe.zremrangebyscore(bucket, 0, current - window_seconds)
    pipe.zadd(bucket, {member: current})
    pipe.zcard(bucket)
    pipe.expire(bucket, window_seconds)

    _, _, count, _ = pipe.execute()
    return count > limit


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    """Full rate-limit quota information for response headers."""

    allowed: bool
    limit: int
    remaining: int
    reset_at: int  # Unix epoch seconds


def check_rate_limit(
    redis: Redis,
    key: str,
    limit: int,
    window_seconds: int,
) -> RateLimitResult:
    """
    Like ``is_rate_limited`` but returns full quota info suitable for
    ``X-RateLimit-*`` response headers.

    Uses ZADD-first pipeline ordering for race-condition-free counting.
    """
    if limit <= 0:
        return RateLimitResult(allowed=True, limit=0, remaining=0, reset_at=0)

    current = int(time.time())
    bucket = f"rate_limit:{key}"
    member = f"{current}:{uuid.uuid4().hex[:8]}"

    pipe = redis.pipeline()
    pipe.zremrangebyscore(bucket, 0, current - window_seconds)
    pipe.zadd(bucket, {member: current})
    pipe.zcard(bucket)
    pipe.expire(bucket, window_seconds)

    _, _, count, _ = pipe.execute()

    allowed = count <= limit
    remaining = max(0, limit - count) if allowed else 0
    reset_at = current + window_seconds

    return RateLimitResult(
        allowed=allowed,
        limit=limit,
        remaining=remaining,
        reset_at=reset_at,
    )
