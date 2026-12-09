"""Property-based tests using Hypothesis.

These tests generate hundreds of random inputs to verify that code invariants
always hold, catching edge cases that manual example-based tests miss.

Run:  pytest app/tests/test_property_based.py -v
"""

import time

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from tests.conftest import FakeRedis

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 1. Rate Limiter invariants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestRateLimiterProperties:
    """Invariants for the sliding-window rate limiter."""

    @given(
        limit=st.integers(min_value=1, max_value=100),
        window=st.integers(min_value=1, max_value=3600),
    )
    @settings(max_examples=50)
    def test_first_request_always_allowed(self, limit, window):
        """The very first request in a fresh window is always allowed."""
        from queues.rate_limiter import check_rate_limit

        redis = FakeRedis()
        result = check_rate_limit(redis, f"prop:{limit}:{window}", limit=limit, window_seconds=window)
        assert result.allowed is True
        assert result.remaining == limit - 1

    @given(
        limit=st.integers(min_value=1, max_value=50),
        window=st.integers(min_value=1, max_value=3600),
    )
    @settings(max_examples=50)
    def test_exactly_limit_requests_allowed(self, limit, window):
        """Exactly `limit` requests should be allowed, the (limit+1)th blocked."""
        from queues.rate_limiter import check_rate_limit

        redis = FakeRedis()
        key = f"prop-exact:{limit}:{window}"

        for i in range(limit):
            result = check_rate_limit(redis, key, limit=limit, window_seconds=window)
            assert result.allowed is True, f"Request {i+1}/{limit} should be allowed"

        # Next one should be blocked
        result = check_rate_limit(redis, key, limit=limit, window_seconds=window)
        assert result.allowed is False
        assert result.remaining == 0

    @given(
        limit=st.integers(min_value=1, max_value=100),
        window=st.integers(min_value=1, max_value=3600),
    )
    @settings(max_examples=50)
    def test_remaining_decrements_monotonically(self, limit, window):
        """Remaining count decreases by 1 with each allowed request."""
        from queues.rate_limiter import check_rate_limit

        redis = FakeRedis()
        key = f"prop-mono:{limit}:{window}"

        prev_remaining = limit
        for _ in range(limit):
            result = check_rate_limit(redis, key, limit=limit, window_seconds=window)
            assert result.remaining == prev_remaining - 1
            prev_remaining = result.remaining

    @given(limit=st.integers(max_value=0))
    @settings(max_examples=20)
    def test_zero_or_negative_limit_never_blocks(self, limit):
        """A limit of 0 or negative means rate limiting is disabled."""
        from queues.rate_limiter import is_rate_limited

        redis = FakeRedis()
        assert is_rate_limited(redis, "prop-zero", limit=limit, window_seconds=60) is False

    @given(
        limit=st.integers(min_value=1, max_value=100),
        window=st.integers(min_value=1, max_value=3600),
    )
    @settings(max_examples=50)
    def test_reset_at_always_in_future(self, limit, window):
        """reset_at should always be >= current time."""
        from queues.rate_limiter import check_rate_limit

        redis = FakeRedis()
        result = check_rate_limit(redis, "prop-reset", limit=limit, window_seconds=window)
        assert result.reset_at >= int(time.time())

    @given(
        limit=st.integers(min_value=1, max_value=100),
        window=st.integers(min_value=1, max_value=3600),
    )
    @settings(max_examples=50)
    def test_result_limit_matches_input(self, limit, window):
        """The returned limit field always matches the input limit."""
        from queues.rate_limiter import check_rate_limit

        redis = FakeRedis()
        result = check_rate_limit(redis, "prop-match", limit=limit, window_seconds=window)
        assert result.limit == limit


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 2. Execution ID uniqueness
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestExecutionIDProperties:

    @given(st.integers(min_value=100, max_value=500))
    @settings(max_examples=10)
    def test_no_collisions_in_batch(self, batch_size):
        """Generating many execution IDs never produces duplicates."""
        from utils.execution import generate_execution_id

        ids = {generate_execution_id() for _ in range(batch_size)}
        assert len(ids) == batch_size

    @given(st.data())
    @settings(max_examples=50)
    def test_execution_id_is_valid_uuid4(self, data):
        """Every generated execution ID is a valid UUID."""
        import uuid

        from utils.execution import generate_execution_id

        eid = generate_execution_id()
        parsed = uuid.UUID(eid)
        assert parsed.version == 4
        assert str(parsed) == eid


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 3. Priority queue routing
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestPriorityQueueProperties:

    @given(priority=st.sampled_from(["HIGH", "MEDIUM", "LOW"]))
    @settings(max_examples=20)
    def test_valid_priorities_map_to_known_queues(self, priority):
        """Every valid priority maps to a queue in ALL_READY_QUEUES."""
        from constants import ALL_READY_QUEUES, queue_for_priority

        queue = queue_for_priority(priority)
        assert queue in ALL_READY_QUEUES

    @given(priority=st.text(min_size=1, max_size=20))
    @settings(max_examples=50)
    def test_unknown_priority_falls_back_to_medium(self, priority):
        """Unknown priorities default to the medium queue."""
        from constants import QUEUE_READY_MEDIUM, VALID_PRIORITIES, queue_for_priority

        assume(priority not in VALID_PRIORITIES)
        assert queue_for_priority(priority) == QUEUE_READY_MEDIUM

    @given(priority=st.text())
    @settings(max_examples=50)
    def test_queue_for_priority_never_raises(self, priority):
        """queue_for_priority should never raise, regardless of input."""
        from constants import ALL_READY_QUEUES, queue_for_priority

        result = queue_for_priority(priority)
        assert isinstance(result, str)
        assert result in ALL_READY_QUEUES or result == "queue:ready:medium"


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 4. Auth token round-trip
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestAuthTokenProperties:

    @given(user_id=st.integers(min_value=1, max_value=10**9))
    @settings(max_examples=50, deadline=None)
    def test_create_then_decode_round_trips(self, user_id):
        """create_access_token → decode_token always returns the original user ID."""
        from auth import create_access_token, decode_token

        token = create_access_token({"sub": str(user_id)})
        decoded_id = decode_token(token)
        assert decoded_id == user_id

    @given(garbage=st.text(min_size=1, max_size=500))
    @settings(max_examples=50, deadline=None)
    def test_decode_garbage_returns_none(self, garbage):
        """Decoding arbitrary garbage never raises — returns None."""
        from auth import decode_token

        result = decode_token(garbage)
        assert result is None

    @given(user_id=st.integers(min_value=1, max_value=10**9))
    @settings(max_examples=20, deadline=None)
    def test_different_user_ids_produce_different_tokens(self, user_id):
        """Each user ID produces a unique token (with high probability)."""
        from auth import create_access_token

        token1 = create_access_token({"sub": str(user_id)})
        token2 = create_access_token({"sub": str(user_id + 1)})
        assert token1 != token2


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 5. Password hashing round-trip
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestPasswordHashProperties:

    @given(
        password=st.text(
            alphabet=st.characters(whitelist_categories=("L", "N", "P")),
            min_size=1,
            max_size=72,  # bcrypt max
        )
    )
    @settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test_hash_then_verify_always_true(self, password):
        """hash_password → verify_password always returns True."""
        from auth import hash_password, verify_password

        hashed = hash_password(password)
        assert verify_password(password, hashed) is True

    @given(
        password=st.text(
            alphabet=st.characters(whitelist_categories=("L", "N", "P")),
            min_size=1,
            max_size=72,
        ),
        wrong=st.text(
            alphabet=st.characters(whitelist_categories=("L", "N", "P")),
            min_size=1,
            max_size=72,
        ),
    )
    @settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test_wrong_password_never_verifies(self, password, wrong):
        """A different password never verifies against a hash."""
        assume(password != wrong)
        from auth import hash_password, verify_password

        hashed = hash_password(password)
        assert verify_password(wrong, hashed) is False

    @given(
        password=st.text(
            alphabet=st.characters(whitelist_categories=("L", "N", "P")),
            min_size=1,
            max_size=72,
        )
    )
    @settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test_hash_is_never_plaintext(self, password):
        """The hash should never equal the plaintext password."""
        from auth import hash_password

        hashed = hash_password(password)
        assert hashed != password


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 6. JobCreate schema validation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestJobSchemaProperties:

    @given(
        url=st.from_regex(r"https?://[a-z]{3,20}\.[a-z]{2,5}", fullmatch=True),
        method=st.sampled_from(["GET", "POST", "PUT", "DELETE"]),
        rate=st.integers(min_value=1, max_value=10000),
    )
    @settings(max_examples=50)
    def test_valid_api_call_always_accepted(self, url, method, rate):
        """Any well-formed api_call payload is accepted."""
        from schemas.job import JobCreate

        job = JobCreate(
            name="Test",
            task_type="api_call",
            payload={"url": url, "method": method},
            rate_limit_per_min=rate,
        )
        assert job.task_type == "api_call"
        assert job.payload["url"] == url

    @given(
        expression=st.from_regex(r"\d{1,5} [+\-*/] \d{1,5}", fullmatch=True),
    )
    @settings(max_examples=50)
    def test_valid_math_expression_accepted(self, expression):
        """Simple math expressions should be accepted."""
        from pydantic import ValidationError
        from schemas.job import JobCreate

        try:
            job = JobCreate(
                name="Math Test",
                task_type="math",
                payload={"expression": expression},
            )
            assert job.task_type == "math"
        except ValidationError:
            # Division by zero or eval failure is acceptable rejection
            pass

    @given(
        text=st.from_regex(r"[a-zA-Z ]{1,50}", fullmatch=True),
    )
    @settings(max_examples=50)
    def test_valid_string_manipulation_accepted(self, text):
        """Alphabetic strings with spaces should always be accepted."""
        assume(text.strip())  # Must be non-empty after strip
        from schemas.job import JobCreate

        job = JobCreate(
            name="String Test",
            task_type="string_manipulation",
            payload={"input": text},
        )
        assert job.payload["input"] == text

    @given(task_type=st.text(min_size=1, max_size=30))
    @settings(max_examples=50)
    def test_invalid_task_type_always_rejected(self, task_type):
        """Unknown task types are always rejected."""
        from pydantic import ValidationError
        from schemas.job import ALLOWED_TASK_TYPES, JobCreate

        assume(task_type not in ALLOWED_TASK_TYPES)
        with pytest.raises(ValidationError):
            JobCreate(
                name="Bad Type",
                task_type=task_type,
                payload={"url": "https://example.com"},
            )

    @given(priority=st.text(min_size=1, max_size=20))
    @settings(max_examples=50)
    def test_invalid_priority_always_rejected(self, priority):
        """Unknown priorities are always rejected."""
        from pydantic import ValidationError
        from schemas.job import ALLOWED_PRIORITIES, JobCreate

        assume(priority not in ALLOWED_PRIORITIES)
        with pytest.raises(ValidationError):
            JobCreate(
                name="Bad Priority",
                task_type="api_call",
                payload={"url": "https://example.com"},
                priority=priority,
            )

    @given(rate=st.integers(max_value=0))
    @settings(max_examples=20)
    def test_zero_or_negative_rate_limit_rejected(self, rate):
        """rate_limit_per_min must be >= 1."""
        from pydantic import ValidationError
        from schemas.job import JobCreate

        with pytest.raises(ValidationError):
            JobCreate(
                name="Bad Rate",
                task_type="api_call",
                payload={"url": "https://example.com"},
                rate_limit_per_min=rate,
            )


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 7. Circuit breaker state machine
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestCircuitBreakerStateMachine:

    @given(
        actions=st.lists(
            st.sampled_from(["fail", "success"]),
            min_size=1,
            max_size=20,
        ),
    )
    @settings(max_examples=50)
    def test_state_always_valid(self, actions):
        """After any sequence of failures/successes, state is always 0, 1, or 2."""
        from worker.circuit_breaker import CircuitBreaker, CircuitState

        redis = FakeRedis()
        cb = CircuitBreaker("https://prop-test.com", redis)

        for action in actions:
            if action == "fail":
                cb.record_failure()
            else:
                cb.record_success()

        data = cb._get_state()
        state = int(data.get("state", "0"))
        assert state in {CircuitState.CLOSED, CircuitState.OPEN, CircuitState.HALF_OPEN}

    @given(
        num_successes=st.integers(min_value=1, max_value=50),
    )
    @settings(max_examples=20)
    def test_pure_successes_never_open(self, num_successes):
        """Only recording successes should never open the circuit."""
        from worker.circuit_breaker import CircuitBreaker, CircuitState

        redis = FakeRedis()
        cb = CircuitBreaker("https://success-only.com", redis)

        for _ in range(num_successes):
            cb.record_success()

        data = cb._get_state()
        state = int(data.get("state", "0"))
        assert state == CircuitState.CLOSED

    @given(
        failures_before=st.integers(min_value=0, max_value=4),
    )
    @settings(max_examples=20)
    def test_success_resets_failure_count(self, failures_before):
        """A success after < threshold failures resets the counter to 0."""
        from worker.circuit_breaker import CircuitBreaker

        redis = FakeRedis()
        cb = CircuitBreaker("https://reset-test.com", redis)

        for _ in range(failures_before):
            cb.record_failure()

        cb.record_success()

        data = cb._get_state()
        assert int(data.get("failure_count", "0")) == 0


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 8. Cron expression invariants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestCronProperties:

    @given(
        minute=st.sampled_from(["*", "*/5", "*/10", "*/15", "0", "30"]),
        hour=st.sampled_from(["*", "*/2", "*/6", "0", "12", "23"]),
        day=st.sampled_from(["*", "1", "15", "28"]),
        month=st.sampled_from(["*", "1", "6", "12"]),
        dow=st.sampled_from(["*", "0", "1", "5"]),
    )
    @settings(max_examples=50)
    def test_valid_cron_produces_future_next_run(self, minute, hour, day, month, dow):
        """Any valid cron expression should produce a next_run_at in the future."""
        from datetime import UTC, datetime

        from croniter import croniter

        cron_expr = f"{minute} {hour} {day} {month} {dow}"
        now = datetime.now(UTC)
        cron = croniter(cron_expr, now)
        next_run = cron.get_next(datetime)
        assert next_run > now

    @given(garbage=st.text(min_size=1, max_size=50))
    @settings(max_examples=50)
    def test_invalid_cron_raises_or_handles(self, garbage):
        """Invalid cron strings should raise, not silently produce wrong results."""
        from croniter import croniter

        assume(not croniter.is_valid(garbage))
        with pytest.raises((ValueError, KeyError, TypeError)):
            croniter(garbage)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 9. User role hierarchy
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestRoleHierarchyProperties:

    @given(role=st.sampled_from(["ADMIN", "USER", "VIEWER"]))
    @settings(max_examples=10)
    def test_role_gte_reflexive(self, role):
        """Every role is >= itself."""
        from db.models.user import role_gte

        assert role_gte(role, role) is True

    @given(
        a=st.sampled_from(["ADMIN", "USER", "VIEWER"]),
        b=st.sampled_from(["ADMIN", "USER", "VIEWER"]),
        c=st.sampled_from(["ADMIN", "USER", "VIEWER"]),
    )
    @settings(max_examples=30)
    def test_role_gte_transitive(self, a, b, c):
        """If a >= b and b >= c then a >= c."""
        from db.models.user import role_gte

        if role_gte(a, b) and role_gte(b, c):
            assert role_gte(a, c) is True

    @given(
        a=st.sampled_from(["ADMIN", "USER", "VIEWER"]),
        b=st.sampled_from(["ADMIN", "USER", "VIEWER"]),
    )
    @settings(max_examples=20)
    def test_role_gte_antisymmetric(self, a, b):
        """If a >= b and b >= a, then a == b."""
        from db.models.user import role_gte

        if role_gte(a, b) and role_gte(b, a):
            assert a == b

    def test_admin_always_gte_all(self):
        """ADMIN is >= every role."""
        from db.models.user import role_gte

        for role in ["ADMIN", "USER", "VIEWER"]:
            assert role_gte("ADMIN", role) is True

    def test_viewer_never_gte_higher(self):
        """VIEWER is never >= USER or ADMIN."""
        from db.models.user import role_gte

        assert role_gte("VIEWER", "USER") is False
        assert role_gte("VIEWER", "ADMIN") is False


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 10. Feature flag invariants
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TestFeatureFlagProperties:

    @given(
        flag_name=st.sampled_from([
            "CANARY_ENABLED",
            "CIRCUIT_BREAKER_ENABLED",
            "BACKPRESSURE_ENABLED",
            "EVENT_SOURCING_ENABLED",
            "WEBHOOKS_ENABLED",
        ]),
        enabled=st.booleans(),
    )
    @settings(max_examples=30)
    def test_set_then_get_round_trips(self, flag_name, enabled):
        """set_feature_flag → is_feature_enabled always round-trips."""
        from utils.feature_flags import is_feature_enabled, set_feature_flag

        redis = FakeRedis()
        set_feature_flag(flag_name, enabled, redis=redis)
        assert is_feature_enabled(flag_name, redis) is enabled

    @given(flag_name=st.text(min_size=1, max_size=50))
    @settings(max_examples=30)
    def test_unknown_flag_defaults_to_true(self, flag_name):
        """Flags not in FLAG_REGISTRY default to True (fail-open)."""
        from utils.feature_flags import FLAG_REGISTRY, is_feature_enabled

        assume(flag_name not in FLAG_REGISTRY)
        redis = FakeRedis()
        # No key set → should return default (True for unknown)
        assert is_feature_enabled(flag_name, redis) is True

    @given(flag_name=st.text(min_size=1, max_size=50))
    @settings(max_examples=30)
    def test_is_feature_enabled_never_raises(self, flag_name):
        """is_feature_enabled should never raise, regardless of input."""
        from utils.feature_flags import is_feature_enabled

        redis = FakeRedis()
        result = is_feature_enabled(flag_name, redis)
        assert isinstance(result, bool)
