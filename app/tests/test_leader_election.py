"""Tests for scheduler leader election using Redis-based distributed locking."""

from unittest.mock import MagicMock, patch

import pytest
import scheduler.runner as runner_module
from scheduler.runner import (
    INSTANCE_ID,
    LEADER_KEY,
    LEADER_TTL,
    STANDBY_RETRY_INTERVAL,
    _release_lock,
    _renew_lock,
    _try_acquire_lock,
    start_scheduler,
)


def _reset_shutdown():
    """Reset the SHUTDOWN flag before each test."""
    runner_module.SHUTDOWN = False


class TestTryAcquireLock:
    """Tests for _try_acquire_lock()."""

    def test_acquires_lock_on_empty_redis(self, fake_redis):
        """Should acquire lock when no leader exists."""
        assert _try_acquire_lock(fake_redis) is True
        assert fake_redis.get(LEADER_KEY) == INSTANCE_ID

    def test_fails_when_another_leader_exists(self, fake_redis):
        """Should fail when another instance already holds the lock."""
        fake_redis.set(LEADER_KEY, "other-host:999", ex=LEADER_TTL)
        assert _try_acquire_lock(fake_redis) is False
        # Original leader's value should be unchanged
        assert fake_redis.get(LEADER_KEY) == "other-host:999"

    def test_sets_ttl_on_lock(self, fake_redis):
        """Lock should have an expiry set."""
        _try_acquire_lock(fake_redis)
        assert fake_redis._expiry.get(LEADER_KEY) == LEADER_TTL

    def test_handles_redis_error(self):
        """Should propagate Redis errors (caller handles them)."""
        broken_redis = MagicMock()
        broken_redis.register_script.return_value.side_effect = ConnectionError("Redis down")
        with pytest.raises(ConnectionError, match="Redis down"):
            _try_acquire_lock(broken_redis)

    def test_reacquires_own_lock_immediately(self, fake_redis):
        """After stepping down during a Redis outage, our own lock may still be
        there; we resume at once instead of waiting out the 30s TTL."""
        fake_redis.set(LEADER_KEY, INSTANCE_ID, ex=5)
        assert _try_acquire_lock(fake_redis) is True
        assert fake_redis._expiry.get(LEADER_KEY) == LEADER_TTL  # refreshed

    def test_instance_id_is_unique_per_process_start(self):
        host, pid, suffix = INSTANCE_ID.rsplit(":", 2)
        assert host and pid.isdigit() and len(suffix) == 8


class TestRenewLock:
    """Tests for _renew_lock()."""

    def test_renews_when_leader(self, fake_redis):
        """Should renew lock when this instance is the leader."""
        fake_redis.set(LEADER_KEY, INSTANCE_ID, ex=5)
        assert _renew_lock(fake_redis) is True
        assert fake_redis.get(LEADER_KEY) == INSTANCE_ID
        assert fake_redis._expiry.get(LEADER_KEY) == LEADER_TTL

    def test_fails_when_lock_expired(self, fake_redis):
        """Should fail when lock doesn't exist (expired)."""
        assert _renew_lock(fake_redis) is False
        assert fake_redis.get(LEADER_KEY) is None  # does not recreate it

    def test_does_not_steal_another_instances_lock(self, fake_redis):
        """Regression: SET XX only checked that *a* lock existed. If ours had
        expired and another scheduler took over, renewing overwrote its lock
        and both instances believed they were leader."""
        fake_redis.set(LEADER_KEY, "other-host:999:abcd1234", ex=LEADER_TTL)
        assert _renew_lock(fake_redis) is False
        assert fake_redis.get(LEADER_KEY) == "other-host:999:abcd1234"


class TestReleaseLock:
    """Tests for _release_lock()."""

    def test_releases_own_lock(self, fake_redis):
        """Should delete lock when this instance owns it."""
        fake_redis.set(LEADER_KEY, INSTANCE_ID, ex=LEADER_TTL)
        _release_lock(fake_redis)
        assert fake_redis.get(LEADER_KEY) is None

    def test_does_not_release_other_leaders_lock(self, fake_redis):
        """Should NOT delete lock when another instance owns it."""
        fake_redis.set(LEADER_KEY, "other-host:999", ex=LEADER_TTL)
        _release_lock(fake_redis)
        assert fake_redis.get(LEADER_KEY) == "other-host:999"

    def test_noop_when_no_lock(self, fake_redis):
        """Should not crash when no lock exists."""
        _release_lock(fake_redis)


class TestStartSchedulerLeaderElection:
    """Tests for start_scheduler() with leader election integration."""

    def test_leader_runs_scheduler(self, fake_redis):
        """Leader instance should call run_scheduler_once."""
        _reset_shutdown()
        call_count = 0

        def fake_run_once(db):
            nonlocal call_count
            call_count += 1
            runner_module.SHUTDOWN = True
            return 0

        with patch.object(runner_module, "run_scheduler_once", side_effect=fake_run_once), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)

        assert call_count >= 1

    def test_standby_does_not_run_scheduler(self, fake_redis):
        """Non-leader instance should NOT call run_scheduler_once."""
        _reset_shutdown()
        fake_redis.set(LEADER_KEY, "other-host:999", ex=LEADER_TTL)

        sleep_calls = 0

        def counting_sleep(seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                runner_module.SHUTDOWN = True

        with patch.object(runner_module, "run_scheduler_once") as mock_run, \
             patch.object(runner_module, "time") as mock_time:
            mock_time.sleep = counting_sleep
            mock_time.monotonic.return_value = 0
            start_scheduler(redis=fake_redis)

        mock_run.assert_not_called()

    def test_lock_released_on_shutdown(self, fake_redis):
        """Lock should be released when scheduler shuts down gracefully."""
        _reset_shutdown()

        def immediate_shutdown(db):
            runner_module.SHUTDOWN = True
            return 0

        with patch.object(runner_module, "run_scheduler_once", side_effect=immediate_shutdown), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)

        assert fake_redis.get(LEADER_KEY) is None

    def test_returns_to_standby_when_lock_lost(self, fake_redis):
        """If lock renewal fails, scheduler should exit leader loop."""
        _reset_shutdown()
        renew_results = iter([True, False])  # succeed once, then fail
        acquire_results = iter([True, False, False])

        run_count = 0
        sleep_count = 0

        def fake_run_once(db):
            nonlocal run_count
            run_count += 1
            return 0

        def counting_sleep(seconds):
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count >= 4:
                runner_module.SHUTDOWN = True

        with patch.object(runner_module, "_renew_lock", side_effect=lambda r=None: next(renew_results, False)), \
             patch.object(runner_module, "_try_acquire_lock", side_effect=lambda r=None: next(acquire_results, False)), \
             patch.object(runner_module, "run_scheduler_once", side_effect=fake_run_once), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = counting_sleep
            start_scheduler(redis=fake_redis)

        assert run_count >= 1

    def test_redis_error_during_acquire_retries(self, fake_redis):
        """Redis connection error on acquire should not crash, should retry."""
        _reset_shutdown()
        attempt = 0

        def flaky_acquire(r=None):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise ConnectionError("Redis temporarily down")
            return True  # Second attempt succeeds

        def immediate_shutdown(db):
            runner_module.SHUTDOWN = True
            return 0

        with patch.object(runner_module, "_try_acquire_lock", side_effect=flaky_acquire), \
             patch.object(runner_module, "_renew_lock", return_value=True), \
             patch.object(runner_module, "run_scheduler_once", side_effect=immediate_shutdown), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)

        assert attempt >= 2

    def test_scheduler_is_leader_metric_set(self, fake_redis):
        """scheduler_is_leader gauge should be set to 1 when leading, 0 on shutdown."""
        _reset_shutdown()

        def immediate_shutdown(db):
            runner_module.SHUTDOWN = True
            return 0

        with patch.object(runner_module, "run_scheduler_once", side_effect=immediate_shutdown), \
             patch.object(runner_module, "_renew_lock", return_value=True), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "scheduler_is_leader") as mock_gauge, \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)

        set_calls = [c[0][0] for c in mock_gauge.set.call_args_list]
        assert 1 in set_calls
        assert set_calls[-1] == 0


@pytest.mark.integration
class TestLeaderLockRealRedis:
    """The real Lua scripts against Redis: ownership is checked atomically."""

    def _as(self, monkeypatch, instance_id):
        monkeypatch.setattr(runner_module, "INSTANCE_ID", instance_id)

    def test_ownership_rules(self, real_redis, monkeypatch):
        self._as(monkeypatch, "A")
        assert _try_acquire_lock(real_redis) is True
        self._as(monkeypatch, "B")
        assert _try_acquire_lock(real_redis) is False
        assert _renew_lock(real_redis) is False          # B can't renew A's lock...
        _release_lock(real_redis)                         # ...or delete it
        assert real_redis.get(LEADER_KEY) == "A"
        self._as(monkeypatch, "A")
        assert _renew_lock(real_redis) is True
        assert 0 < real_redis.ttl(LEADER_KEY) <= LEADER_TTL
        _release_lock(real_redis)
        assert real_redis.get(LEADER_KEY) is None

    def test_expired_leader_cannot_steal_back_by_renewing(self, real_redis, monkeypatch):
        """A's lock expires (e.g. a long GC pause), B takes over; A's next
        renew must fail - with SET XX it overwrote B's lock (two leaders)."""
        import time

        monkeypatch.setattr(runner_module, "LEADER_TTL", 1)
        self._as(monkeypatch, "A")
        assert _try_acquire_lock(real_redis) is True
        time.sleep(1.3)  # A's lock expires
        self._as(monkeypatch, "B")
        assert _try_acquire_lock(real_redis) is True
        self._as(monkeypatch, "A")
        assert _renew_lock(real_redis) is False
        assert real_redis.get(LEADER_KEY) == "B"

    def test_resumes_own_lock_after_outage(self, real_redis, monkeypatch):
        self._as(monkeypatch, "A")
        assert _try_acquire_lock(real_redis) is True
        # Stepped down (couldn't renew during a Redis blip), lock still there:
        assert _try_acquire_lock(real_redis) is True
        assert real_redis.ttl(LEADER_KEY) > LEADER_TTL - 2

    def test_exactly_one_winner_among_concurrent_contenders(self, real_redis):
        import threading

        from scheduler.runner import _LOCK_ACQUIRE_LUA

        winners, barrier = [], threading.Barrier(10)

        def contend(name):
            barrier.wait()
            script = real_redis.register_script(_LOCK_ACQUIRE_LUA)
            if script(keys=[LEADER_KEY], args=[name, LEADER_TTL], client=real_redis) == 1:
                winners.append(name)

        threads = [threading.Thread(target=contend, args=(f"inst-{i}",)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(winners) == 1
        assert real_redis.get(LEADER_KEY) == winners[0]


def _loop_errors(stage: str) -> float:
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value("scheduler_loop_errors_total", {"stage": stage}) or 0.0


class TestSchedulerSurvivesRedisErrors:
    """Regression: a Redis timeout in the leader loop used to kill the scheduler process."""

    def test_renew_error_steps_down_then_resumes(self, fake_redis):
        from redis.exceptions import TimeoutError as RedisTimeoutError

        _reset_shutdown()
        renew = iter([RedisTimeoutError("Timeout reading from redis"), True, True])
        runs = []

        def renew_lock(r=None):
            result = next(renew, True)
            if isinstance(result, Exception):
                raise result
            return result

        def fake_run_once(db):
            runs.append(1)
            runner_module.SHUTDOWN = True
            return 0

        before = _loop_errors("renew")
        with patch.object(runner_module, "_try_acquire_lock", return_value=True) as acquire, \
             patch.object(runner_module, "_renew_lock", side_effect=renew_lock), \
             patch.object(runner_module, "run_scheduler_once", side_effect=fake_run_once), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "scheduler_is_leader") as gauge, \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)  # must not raise

        assert _loop_errors("renew") == before + 1
        assert acquire.call_count == 2  # stepped down, then re-acquired
        assert runs == [1]  # scheduling resumed after recovery
        # gauge went 1 (leader) -> 0 (stepped down) -> 1 (re-acquired)
        sets = [c[0][0] for c in gauge.set.call_args_list]
        assert sets[:3] == [1, 0, 1]

    def test_renew_error_does_not_schedule_in_that_cycle(self, fake_redis):
        from redis.exceptions import ConnectionError as RedisConnectionError

        _reset_shutdown()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                runner_module.SHUTDOWN = True

        acquire = iter([True, RedisConnectionError("down"), RedisConnectionError("down")])

        def try_acquire(r=None):
            result = next(acquire)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(runner_module, "_try_acquire_lock", side_effect=try_acquire), \
             patch.object(runner_module, "_renew_lock", side_effect=RedisConnectionError("down")), \
             patch.object(runner_module, "run_scheduler_once") as run_once, \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = sleep
            start_scheduler(redis=fake_redis)

        run_once.assert_not_called()  # never schedules without a confirmed lock
        assert sleeps == [STANDBY_RETRY_INTERVAL, STANDBY_RETRY_INTERVAL]

    def test_backpressure_error_skips_cycle(self, fake_redis):
        from redis.exceptions import TimeoutError as RedisTimeoutError

        _reset_shutdown()
        checks = iter([RedisTimeoutError("llen timed out"), (False, None)])

        def check_bp(r, active):
            result = next(checks)
            if isinstance(result, Exception):
                raise result
            return result

        runs = []

        def fake_run_once(db):
            runs.append(1)
            runner_module.SHUTDOWN = True
            return 0

        before = _loop_errors("backpressure")
        with patch.object(runner_module, "_renew_lock", return_value=True), \
             patch.object(runner_module, "is_feature_enabled", return_value=True), \
             patch.object(runner_module, "_inject_canary"), \
             patch.object(runner_module, "_check_backpressure", side_effect=check_bp), \
             patch.object(runner_module, "run_scheduler_once", side_effect=fake_run_once), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "sweep_blocked_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)

        assert _loop_errors("backpressure") == before + 1
        assert runs == [1]  # only the healthy cycle scheduled

    def test_release_error_on_shutdown_is_not_fatal(self, fake_redis):
        from redis.exceptions import ConnectionError as RedisConnectionError

        _reset_shutdown()

        def immediate_shutdown(db):
            runner_module.SHUTDOWN = True
            return 0

        before = _loop_errors("release")
        with patch.object(runner_module, "_renew_lock", return_value=True), \
             patch.object(runner_module, "_release_lock", side_effect=RedisConnectionError("gone")), \
             patch.object(runner_module, "run_scheduler_once", side_effect=immediate_shutdown), \
             patch.object(runner_module, "recover_orphaned_executions"), \
             patch.object(runner_module, "SessionLocal", return_value=MagicMock()), \
             patch.object(runner_module, "scheduler_is_leader") as gauge, \
             patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = MagicMock()
            start_scheduler(redis=fake_redis)  # must not raise

        assert _loop_errors("release") == before + 1
        assert gauge.set.call_args_list[-1][0][0] == 0

    def test_survives_real_connection_refused(self):
        # Real redis-py client against a closed port: genuine error path.
        import redis
        from queues.redis_client import build_retry_policy

        _reset_shutdown()
        client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2,
                             retry=build_retry_policy(), decode_responses=True)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            runner_module.SHUTDOWN = True

        before = _loop_errors("acquire")
        with patch.object(runner_module, "time") as mock_time:
            mock_time.monotonic.return_value = 0
            mock_time.sleep = sleep
            start_scheduler(redis=client)  # must not raise

        assert _loop_errors("acquire") == before + 1
        assert sleeps == [STANDBY_RETRY_INTERVAL]
