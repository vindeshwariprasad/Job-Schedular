"""Tests for backpressure mechanism in scheduler runner."""

from unittest.mock import patch

from scheduler.runner import _check_backpressure


class TestCheckBackpressure:
    """Tests for the _check_backpressure function."""

    def _fill_queues(self, fake_redis, total_depth):
        """Fill ready queues to reach a specific total depth."""
        # Distribute across queues (put everything in medium for simplicity)
        for _ in range(total_depth):
            fake_redis.lpush("queue:ready:medium", "item")

    def test_no_backpressure_when_below_warn(self, fake_redis):
        self._fill_queues(fake_redis, 500)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active") as gauge:
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is False
        assert sleep_time is None
        gauge.set.assert_called_once_with(0)

    def test_warn_backpressure_active(self, fake_redis):
        self._fill_queues(fake_redis, 1500)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active") as gauge:
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is True
        assert sleep_time == 5
        gauge.set.assert_called_once_with(1)

    def test_critical_backpressure_active(self, fake_redis):
        self._fill_queues(fake_redis, 6000)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active") as gauge:
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is True
        assert sleep_time == 30
        gauge.set.assert_called_once_with(1)

    def test_backpressure_lifted(self, fake_redis):
        """When backpressure was active and queue depth drops, should return False."""
        self._fill_queues(fake_redis, 100)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active") as gauge:
            is_active, sleep_time = _check_backpressure(fake_redis, True)

        assert is_active is False
        assert sleep_time is None
        gauge.set.assert_called_once_with(0)

    def test_exactly_at_warn_threshold(self, fake_redis):
        """At exactly the warn threshold, should NOT trigger (must exceed)."""
        self._fill_queues(fake_redis, 1000)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active"):
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is False
        assert sleep_time is None

    def test_exactly_at_critical_threshold(self, fake_redis):
        """At exactly the critical threshold, should NOT trigger critical (must exceed)."""
        self._fill_queues(fake_redis, 5000)

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active"):
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        # Should be warn-level, not critical
        assert is_active is True
        assert sleep_time == 5

    def test_checks_all_ready_queues(self, fake_redis):
        """Backpressure should consider total depth across all priority queues."""
        # Spread items across all queues: 400 each = 1200 total
        for _ in range(400):
            fake_redis.lpush("queue:ready:high", "h")
            fake_redis.lpush("queue:ready:medium", "m")
            fake_redis.lpush("queue:ready:low", "l")

        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active"):
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is True
        assert sleep_time == 5

    def test_empty_queues_no_backpressure(self, fake_redis):
        with patch("scheduler.runner.BACKPRESSURE_WARN_THRESHOLD", 1000), \
             patch("scheduler.runner.BACKPRESSURE_CRITICAL_THRESHOLD", 5000), \
             patch("scheduler.runner.scheduler_backpressure_active") as gauge:
            is_active, sleep_time = _check_backpressure(fake_redis, False)

        assert is_active is False
        assert sleep_time is None
        gauge.set.assert_called_once_with(0)


class TestMaintenanceUnderBackpressure:
    """Backpressure holds back NEW executions only; recovery work keeps running."""

    def _run(self, fake_redis, monkeypatch, *, seconds, drain_at=None):
        """Drive the leader loop on a simulated clock for `seconds` of time."""
        from unittest.mock import MagicMock

        import scheduler.runner as runner
        import services.webhook_service as webhook_service

        runner.SHUTDOWN = False
        monkeypatch.setattr(runner, "BACKPRESSURE_WARN_THRESHOLD", 2)
        monkeypatch.setattr(runner, "BACKPRESSURE_CRITICAL_THRESHOLD", 3)
        for _ in range(10):  # well past CRITICAL
            fake_redis.lpush("queue:ready:low", "backlog")

        clock = {"t": 1000.0}
        sleeps: list[float] = []

        def sleep(s):
            sleeps.append(s)
            clock["t"] += s
            if drain_at is not None and clock["t"] - 1000.0 >= drain_at:
                fake_redis._lists.pop("queue:ready:low", None)  # workers drained it
            if clock["t"] - 1000.0 >= seconds:
                runner.SHUTDOWN = True

        mocks = {name: MagicMock(return_value=0) for name in (
            "run_scheduler_once", "recover_stale_running", "recover_orphaned_executions",
            "sweep_blocked_executions")}
        deliver, cleanup = MagicMock(), MagicMock()
        monkeypatch.setattr(webhook_service, "deliver_pending_webhooks", deliver)
        monkeypatch.setattr(webhook_service, "cleanup_old_deliveries", cleanup)
        for name, m in mocks.items():
            monkeypatch.setattr(runner, name, m)
        monkeypatch.setattr(runner, "_renew_lock", lambda r: True)
        monkeypatch.setattr(runner, "_inject_canary", lambda r: None)
        monkeypatch.setattr(runner, "SessionLocal", lambda: MagicMock())
        monkeypatch.setattr(runner, "is_feature_enabled", lambda name, r=None: True)
        fake_time = MagicMock()
        fake_time.monotonic = lambda: clock["t"]
        fake_time.sleep = sleep
        monkeypatch.setattr(runner, "time", fake_time)
        before = runner.scheduler_cycles_throttled_total._value.get()
        runner.start_scheduler(redis=fake_redis)
        throttled = runner.scheduler_cycles_throttled_total._value.get() - before
        return mocks, deliver, sleeps, throttled, runner

    def test_recovery_keeps_running_while_new_work_is_held(self, fake_redis, monkeypatch):
        mocks, deliver, sleeps, throttled, runner = self._run(fake_redis, monkeypatch, seconds=95)

        mocks["run_scheduler_once"].assert_not_called()          # no new executions
        assert throttled >= 1
        # ...but maintenance ran on its normal cadence the whole time
        assert mocks["recover_stale_running"].call_count >= 95 // runner.WATCHDOG_INTERVAL
        assert mocks["recover_orphaned_executions"].call_count >= 95 // runner.RECOVERY_INTERVAL
        assert mocks["sweep_blocked_executions"].call_count >= 2
        assert deliver.call_count >= 2
        # The 30s CRITICAL pause never oversleeps the watchdog.
        assert max(sleeps) <= runner.WATCHDOG_INTERVAL

    def test_due_delayed_retry_is_promoted_under_backpressure(self, fake_redis, monkeypatch):
        from queues.delay_queue import schedule_delayed

        schedule_delayed(fake_redis, "HIGH", '{"execution_id": "retry-1"}', 0)
        self._run(fake_redis, monkeypatch, seconds=5)
        assert fake_redis.lrange("queue:ready:high", 0, -1) == ['{"execution_id": "retry-1"}']
        assert fake_redis.zcard("queue:delayed:high") == 0

    def test_new_work_resumes_when_the_queue_drains(self, fake_redis, monkeypatch):
        mocks, *_ = self._run(fake_redis, monkeypatch, seconds=60, drain_at=20)
        assert mocks["run_scheduler_once"].called
