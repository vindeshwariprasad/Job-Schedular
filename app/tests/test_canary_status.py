"""utils.canary_status: judging the scheduler -> queue -> worker pipeline from Redis."""

import pytest
from utils.canary_status import STALE_AFTER, canary_status, record_injected

from tests.conftest import FakeRedis

NOW = 1_000_000.0


def status(**fields):
    r = FakeRedis()
    if fields:
        r.hset("canary:status", mapping={k: str(v) for k, v in fields.items()})
    return canary_status(r, now=NOW)


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, "unknown"),                                                        # fresh deploy
    ({"last_success_at": NOW - 60}, "healthy"),
    ({"last_success_at": NOW - STALE_AFTER - 1}, "stale"),                  # no leader injecting
    ({"last_injected_at": NOW - 30}, "pending"),                            # first canary on its way
    ({"last_injected_at": NOW - STALE_AFTER - 1}, "stale"),                 # injected, never processed
    ({"last_success_at": NOW - 400, "last_injected_at": NOW - 100}, "pending"),
    ({"last_success_at": NOW - 9000, "last_injected_at": NOW - STALE_AFTER - 1}, "stale"),  # workers died
    ({"last_success_at": NOW - 10, "last_injected_at": NOW - 20}, "healthy"),
    ({"last_success_at": NOW - 10, "consecutive_failures": 3}, "failing"),
    ({"last_success_at": "garbage"}, "unknown"),
    # Canaries keep arriving every interval while workers are down: the newest
    # injection is always recent, but the pipeline hasn't worked for long.
    ({"last_success_at": NOW - STALE_AFTER - 1, "last_injected_at": NOW - 5}, "stale"),
    ({"first_injected_at": NOW - STALE_AFTER - 1, "last_injected_at": NOW - 5}, "stale"),
    ({"first_injected_at": NOW - 30, "last_injected_at": NOW - 5}, "pending"),
])
def test_status(fields, expected):
    assert status(**fields) == expected


def test_redis_error_is_unknown():
    class Broken:
        def hgetall(self, key):
            raise ConnectionError("down")
    assert canary_status(Broken(), now=NOW) == "unknown"


def test_bytes_from_a_real_redis_client():
    class Raw:
        def hgetall(self, key):
            return {b"last_success_at": str(NOW - 5).encode()}
    assert canary_status(Raw(), now=NOW) == "healthy"


def test_end_to_end_with_the_worker(monkeypatch):
    """Injection marks it pending; the worker's processing marks it healthy."""
    import json
    import time

    from scheduler import runner
    from worker import worker as w

    r = FakeRedis()
    runner._inject_canary(r)
    assert canary_status(r) == "pending"
    payload = r.lrange("queue:ready:medium", 0, -1)[0]
    monkeypatch.setattr(w, "redis_client", r)
    w.handle_task(payload if isinstance(payload, str) else json.dumps(payload))
    assert canary_status(r, now=time.time() + 1) == "healthy"


def test_workers_down_goes_stale_despite_new_canaries():
    """Regression found live: a new canary every interval kept it "pending" forever."""
    r = FakeRedis()
    for i in range(12):  # one injection every STALE_AFTER/3, nothing processed
        record_injected(r, now=NOW + i * STALE_AFTER / 3)
    assert canary_status(r, now=NOW + 11 * STALE_AFTER / 3 + 1) == "stale"


def test_record_injected():
    r = FakeRedis()
    record_injected(r, now=NOW)
    assert canary_status(r, now=NOW + 1) == "pending"
