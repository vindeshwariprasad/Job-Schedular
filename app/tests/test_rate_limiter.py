"""Tests for the sliding-window rate limiter (ZADD-first pipeline ordering)."""

import time

from queues.rate_limiter import RateLimitResult, check_rate_limit, is_rate_limited


class TestIsRateLimited:
    """Tests for the boolean ``is_rate_limited`` function."""

    def test_not_limited_under_threshold(self, fake_redis):
        """Should allow requests when count is below the limit."""
        result = is_rate_limited(fake_redis, key="job:1", limit=5, window_seconds=60)
        assert result is False

    def test_limited_when_exceeding_limit(self, fake_redis):
        """Should block when requests exceed the limit within the window.

        With ZADD-first ordering, the current request is always counted.
        5 existing + 1 new = 6, which exceeds limit=5.
        """
        now = int(time.time())
        for i in range(5):
            fake_redis.zadd("rate_limit:job:1", {f"{now}:{i}": now})

        result = is_rate_limited(fake_redis, key="job:1", limit=5, window_seconds=60)
        assert result is True

    def test_allowed_at_exact_limit(self, fake_redis):
        """Should allow when count equals limit (not strictly greater).

        4 existing + 1 new = 5, which equals limit=5 → allowed.
        """
        now = int(time.time())
        for i in range(4):
            fake_redis.zadd("rate_limit:job:1", {f"{now}:{i}": now})

        result = is_rate_limited(fake_redis, key="job:1", limit=5, window_seconds=60)
        assert result is False

    def test_different_keys_independent(self, fake_redis):
        """Rate limits for different jobs should not interfere."""
        for _ in range(5):
            is_rate_limited(fake_redis, key="job:1", limit=5, window_seconds=60)

        # job:2 should still be allowed
        result = is_rate_limited(fake_redis, key="job:2", limit=5, window_seconds=60)
        assert result is False

    def test_expired_entries_cleared(self, fake_redis):
        """Entries outside the window should be cleaned up, allowing new requests."""
        old_time = int(time.time()) - 120  # 2 minutes ago
        for i in range(5):
            fake_redis.zadd("rate_limit:job:1", {f"{old_time}:{i}": old_time})

        # These are all outside the 60s window, so should not count
        result = is_rate_limited(fake_redis, key="job:1", limit=5, window_seconds=60)
        assert result is False

    def test_zero_limit_always_allows(self, fake_redis):
        """A zero limit should never rate-limit (disabled)."""
        result = is_rate_limited(fake_redis, key="job:1", limit=0, window_seconds=60)
        assert result is False


class TestCheckRateLimit:
    """Tests for ``check_rate_limit`` which returns full quota info."""

    def test_returns_rate_limit_result_dataclass(self, fake_redis):
        """Should return a RateLimitResult instance."""
        result = check_rate_limit(fake_redis, key="user:1", limit=100, window_seconds=60)
        assert isinstance(result, RateLimitResult)

    def test_allowed_under_limit(self, fake_redis):
        """Should be allowed when count is under limit."""
        result = check_rate_limit(fake_redis, key="user:1", limit=100, window_seconds=60)
        assert result.allowed is True
        assert result.limit == 100
        assert result.remaining == 99  # 100 - 1 (current request)

    def test_blocked_when_exceeding_limit(self, fake_redis):
        """Should block when requests exceed the limit."""
        now = int(time.time())
        for i in range(100):
            fake_redis.zadd("rate_limit:user:1", {f"{now}:{i}": now})

        result = check_rate_limit(fake_redis, key="user:1", limit=100, window_seconds=60)
        assert result.allowed is False
        assert result.remaining == 0

    def test_remaining_decrements(self, fake_redis):
        """Remaining should decrease as requests accumulate."""
        # First request: remaining = limit - 1
        r1 = check_rate_limit(fake_redis, key="user:1", limit=5, window_seconds=60)
        assert r1.remaining == 4

        # Second request: remaining = limit - 2
        r2 = check_rate_limit(fake_redis, key="user:1", limit=5, window_seconds=60)
        assert r2.remaining == 3

    def test_reset_at_is_future_epoch(self, fake_redis):
        """reset_at should be current time + window_seconds."""
        before = int(time.time())
        result = check_rate_limit(fake_redis, key="user:1", limit=100, window_seconds=60)
        after = int(time.time())

        assert result.reset_at >= before + 60
        assert result.reset_at <= after + 60

    def test_zero_limit_always_allowed(self, fake_redis):
        """A zero limit should return allowed with zero remaining."""
        result = check_rate_limit(fake_redis, key="user:1", limit=0, window_seconds=60)
        assert result.allowed is True
        assert result.limit == 0
        assert result.remaining == 0
        assert result.reset_at == 0

    def test_result_is_frozen(self, fake_redis):
        """RateLimitResult should be immutable."""
        result = check_rate_limit(fake_redis, key="user:1", limit=100, window_seconds=60)
        try:
            result.allowed = False  # type: ignore[misc]
            raise AssertionError("Should have raised FrozenInstanceError")
        except AttributeError:
            pass  # Expected — frozen dataclass
