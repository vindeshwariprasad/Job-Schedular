"""Worker polling loop: non-blocking claims, priority fairness, Redis-outage survival.

Regression tests for a production bug: the loop used BRPOPLPUSH with
timeout=0, which blocks *forever* on an empty queue (starving the other
priorities) and, with redis-py 8's 5s socket timeout, raised an uncaught
TimeoutError that killed the worker process seconds after start.
"""

import asyncio
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis
from constants import QUEUE_PROCESSING, QUEUE_READY_HIGH, QUEUE_READY_LOW, QUEUE_READY_MEDIUM
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from worker import worker as w

from tests.conftest import FakeRedis

HIGH_FIRST = [QUEUE_READY_HIGH, QUEUE_READY_MEDIUM, QUEUE_READY_LOW]


@pytest.fixture(autouse=True)
def _reset_shutdown(monkeypatch):
    monkeypatch.setattr(w, "SHUTDOWN", False)
    monkeypatch.setattr(w, "update_queue_metrics", lambda r: None)
    yield


def loop_errors(kind: str) -> float:
    return REGISTRY.get_sample_value("worker_loop_errors_total", {"kind": kind}) or 0.0


class SleepRecorder:
    """Replaces _sleep_unless_shutdown: records durations, stops the loop after N sleeps."""

    def __init__(self, stop_after: int):
        self.calls: list[float] = []
        self.stop_after = stop_after

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if len(self.calls) >= self.stop_after:
            w.SHUTDOWN = True


def run_loop_with(monkeypatch, redis_client, stop_after: int, handled: list | None = None) -> SleepRecorder:
    recorder = SleepRecorder(stop_after)
    monkeypatch.setattr(w, "_sleep_unless_shutdown", recorder)
    if handled is not None:
        monkeypatch.setattr(w, "handle_task", handled.append)
    w.worker_loop(redis_client)
    return recorder


# ─── Claiming ─────────────────────────────────────────


class TestClaimNextTask:
    def test_takes_from_medium_when_high_is_empty(self, monkeypatch):
        r = FakeRedis()
        r.lpush(QUEUE_READY_MEDIUM, "job-m")
        monkeypatch.setattr(w, "_pick_queue_order", lambda: HIGH_FIRST)

        assert w._claim_next_task(r) == "job-m"
        assert r.lrange(QUEUE_PROCESSING, 0, -1) == ["job-m"]
        assert r.llen(QUEUE_READY_MEDIUM) == 0

    def test_respects_queue_order(self, monkeypatch):
        r = FakeRedis()
        r.lpush(QUEUE_READY_LOW, "job-l")
        r.lpush(QUEUE_READY_HIGH, "job-h")
        monkeypatch.setattr(w, "_pick_queue_order", lambda: HIGH_FIRST)
        assert w._claim_next_task(r) == "job-h"

    def test_fifo_within_a_queue(self, monkeypatch):
        r = FakeRedis()
        r.lpush(QUEUE_READY_MEDIUM, "first")
        r.lpush(QUEUE_READY_MEDIUM, "second")
        monkeypatch.setattr(w, "_pick_queue_order", lambda: HIGH_FIRST)
        assert w._claim_next_task(r) == "first"

    def test_returns_none_when_all_empty(self):
        r = FakeRedis()
        assert w._claim_next_task(r) is None
        assert r.llen(QUEUE_PROCESSING) == 0

    def test_never_uses_blocking_pop(self):
        r = MagicMock()
        r.rpoplpush.return_value = None
        w._claim_next_task(r)
        r.brpoplpush.assert_not_called()
        assert r.rpoplpush.call_count == 3


# ─── Loop behaviour ───────────────────────────────────


class TestWorkerLoop:
    def test_processes_low_priority_job_when_high_is_empty(self, monkeypatch):
        r = FakeRedis()
        r.lpush(QUEUE_READY_LOW, "job-l")
        handled = []
        monkeypatch.setattr(w, "_pick_queue_order", lambda: HIGH_FIRST)
        run_loop_with(monkeypatch, r, stop_after=1, handled=handled)
        time.sleep(0.05)  # handle_task runs in the executor
        assert handled == ["job-l"]

    def test_idle_sleep_backs_off_and_caps(self, monkeypatch):
        monkeypatch.setattr(w, "WORKER_POLL_TIMEOUT", 1.0)
        rec = run_loop_with(monkeypatch, FakeRedis(), stop_after=6)
        assert rec.calls == [0.1, 0.2, 0.4, 0.8, 1.0, 1.0]

    def test_idle_sleep_resets_after_a_task(self, monkeypatch):
        r = FakeRedis()
        handled = []
        rec = SleepRecorder(stop_after=5)

        def sleep(seconds):
            rec(seconds)
            if len(rec.calls) == 3:
                r.lpush(QUEUE_READY_MEDIUM, "job")  # work arrives while idle

        monkeypatch.setattr(w, "_sleep_unless_shutdown", sleep)
        monkeypatch.setattr(w, "handle_task", handled.append)
        w.worker_loop(r)
        assert rec.calls == [0.1, 0.2, 0.4, 0.1, 0.2]
        assert handled == ["job"]

    def test_survives_redis_timeouts_and_recovers(self, monkeypatch):
        r = FakeRedis()
        r.lpush(QUEUE_READY_MEDIUM, "job")
        real = r.rpoplpush
        failures = {"left": 3}

        def flaky(src, dst):
            if failures["left"]:
                failures["left"] -= 1
                raise RedisTimeoutError("Timeout reading from redis:6379")
            return real(src, dst)

        r.rpoplpush = flaky
        handled = []
        before = loop_errors("redis")
        rec = run_loop_with(monkeypatch, r, stop_after=4, handled=handled)
        time.sleep(0.05)

        assert handled == ["job"]  # process stayed alive and processed the job
        assert loop_errors("redis") == before + 3
        assert rec.calls[:3] == [1.0, 2.0, 4.0]  # exponential backoff
        assert rec.calls[3] == w.IDLE_POLL_MIN  # back to normal idle polling

    def test_backoff_is_capped(self, monkeypatch):
        r = MagicMock()
        r.rpoplpush.side_effect = RedisConnectionError("refused")
        rec = run_loop_with(monkeypatch, r, stop_after=8)
        assert rec.calls == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]

    def test_survives_unexpected_errors(self, monkeypatch):
        def boom(_r):
            raise ValueError("bug in metrics code")

        monkeypatch.setattr(w, "update_queue_metrics", boom)
        before = loop_errors("unexpected")
        rec = run_loop_with(monkeypatch, FakeRedis(), stop_after=2)
        assert loop_errors("unexpected") == before + 2
        assert rec.calls == [1.0, 2.0]

    def test_survives_real_connection_refused(self, monkeypatch):
        # Real redis-py client (with the production retry policy) against a
        # closed port: the genuine ConnectionError path, not a mock.
        from queues.redis_client import build_retry_policy

        client = redis.Redis(
            host="127.0.0.1", port=1, socket_connect_timeout=0.2,
            retry=build_retry_policy(), decode_responses=True,
        )
        before = loop_errors("redis")
        rec = run_loop_with(monkeypatch, client, stop_after=1)
        assert loop_errors("redis") == before + 1
        assert rec.calls == [w.REDIS_BACKOFF_MIN]


class TestSleepUnlessShutdown:
    def test_sleeps_full_duration(self):
        started = time.monotonic()
        w._sleep_unless_shutdown(0.25)
        assert 0.2 <= time.monotonic() - started < 3.0

    def test_returns_promptly_on_shutdown(self):
        threading.Timer(0.1, lambda: setattr(w, "SHUTDOWN", True)).start()
        started = time.monotonic()
        w._sleep_unless_shutdown(30)
        assert time.monotonic() - started < 3.0  # vs. the full 30s without the shutdown check


# ─── Redis client policy ──────────────────────────────


class TestRedisClientPolicy:
    def test_explicit_timeouts(self):
        from queues.redis_client import redis_client

        kwargs = redis_client.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == 5
        assert kwargs["socket_connect_timeout"] == 5
        assert kwargs["health_check_interval"] == 30

    def test_retries_once_on_connection_error_only(self):
        from queues.redis_client import build_retry_policy

        retry = build_retry_policy()
        assert retry._retries == 1
        assert RedisConnectionError in retry._supported_errors
        # A timed-out command may already have run on the server; retrying
        # LPUSH/RPOPLPUSH could enqueue or move a task twice.
        assert RedisTimeoutError not in retry._supported_errors


# ─── WebSocket pub/sub listener ───────────────────────


class TestRedisListenerReconnect:
    def test_closes_broken_connection_before_reconnecting(self):
        import websocket.redis_listener as rl

        pubsub = MagicMock()
        pubsub.subscribe = AsyncMock(side_effect=RedisConnectionError("down"))
        pubsub.aclose = AsyncMock()
        client = MagicMock()
        client.pubsub.return_value = pubsub
        client.aclose = AsyncMock()

        async def stop(_seconds):
            raise asyncio.CancelledError

        with patch.object(rl.aioredis, "from_url", return_value=client), \
             patch.object(rl.asyncio, "sleep", side_effect=stop):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(rl.listen_to_execution_updates())

        pubsub.aclose.assert_awaited()
        client.aclose.assert_awaited()

    def test_close_quietly_ignores_errors_and_none(self):
        import websocket.redis_listener as rl

        broken = MagicMock()
        broken.aclose = AsyncMock(side_effect=OSError("already closed"))
        asyncio.run(rl._close_quietly(None, broken))  # must not raise
        broken.aclose.assert_awaited()


# ─── Real Redis (integration) ─────────────────────────


@pytest.mark.integration
class TestWorkerLoopRealRedis:
    def test_claim_does_not_block_on_empty_high_queue(self, real_redis, monkeypatch):
        real_redis.lpush(QUEUE_READY_MEDIUM, "job-m")
        monkeypatch.setattr(w, "_pick_queue_order", lambda: HIGH_FIRST)

        started = time.monotonic()
        task = w._claim_next_task(real_redis)

        assert task == "job-m"
        assert time.monotonic() - started < 3.0  # previously blocked forever here
        assert real_redis.lrange(QUEUE_PROCESSING, 0, -1) == ["job-m"]

    def test_loop_drains_all_priorities(self, real_redis, monkeypatch):
        for q, name in ((QUEUE_READY_HIGH, "h"), (QUEUE_READY_MEDIUM, "m"), (QUEUE_READY_LOW, "l")):
            real_redis.lpush(q, name)
        handled = []
        lock = threading.Lock()

        def handle(task):
            with lock:
                handled.append(task)

        monkeypatch.setattr(w, "handle_task", handle)
        monkeypatch.setattr(w, "_sleep_unless_shutdown", lambda s: time.sleep(min(s, 0.05)))
        t = threading.Thread(target=w.worker_loop, args=(real_redis,), daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while len(handled) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        w.SHUTDOWN = True
        t.join(5)

        assert sorted(handled) == ["h", "l", "m"]
        assert not t.is_alive()
        assert real_redis.llen(QUEUE_PROCESSING) == 3  # handle_task (patched) owns removal

    def test_idle_loop_survives_longer_than_socket_timeout(self, real_redis, monkeypatch):
        # A client with a 1s socket timeout: the old blocking call raised
        # TimeoutError after 1s on an empty queue and killed the loop.
        from tests.conftest_integration import INTEGRATION_REDIS_URL

        client = redis.Redis.from_url(INTEGRATION_REDIS_URL, decode_responses=True, socket_timeout=1)
        monkeypatch.setattr(w, "_sleep_unless_shutdown", lambda s: time.sleep(min(s, 0.2)))
        before = loop_errors("redis")
        t = threading.Thread(target=w.worker_loop, args=(client,), daemon=True)
        t.start()
        time.sleep(2.5)
        alive = t.is_alive()
        real_redis.lpush(QUEUE_READY_LOW, "late-job")
        time.sleep(0.5)
        w.SHUTDOWN = True
        t.join(5)

        assert alive
        assert loop_errors("redis") == before
        assert real_redis.llen(QUEUE_READY_LOW) == 0  # picked up after the idle period
