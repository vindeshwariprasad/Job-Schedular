"""Delayed queue: jobs that must wait before running again.

Used for retry backoff, circuit-open waits and rate-limit waits. Replaces
``time.sleep(backoff)`` inside a worker thread followed by a push, which

* blocked one of the worker's threads for the whole backoff, and
* left the job PENDING in *no* queue meanwhile, so orphan recovery
  re-queued it and the job ran twice.

Layout: one sorted set per priority (``queue:delayed:{high,medium,low}``),
member = the queue message, score = due time. The scheduler leader promotes
due members into the matching ready list.

All scripts are Lua, so each step is atomic in Redis:

* due times and "now" both come from Redis's own clock (``TIME``), so hosts
  with different clocks can't make retries fire early or late;
* promotion removes and pushes in one step, so a member is never promoted
  twice (e.g. two schedulers during a leader handover) or lost in between.
"""

from __future__ import annotations

import json

from constants import ALL_DELAYED_QUEUES, DELAYED_TO_READY, delayed_queue_for_priority
from redis import Redis

PROMOTE_BATCH = 100

# Each script starts with a marker comment (used by the test double).
_SCHEDULE_LUA = """-- jobsched:schedule
redis.replicate_commands()
local t = redis.call('TIME')
local due = tonumber(t[1]) + tonumber(t[2]) / 1000000 + tonumber(ARGV[2])
redis.call('ZADD', KEYS[1], due, ARGV[1])
return tostring(due)
"""

_PROMOTE_LUA = """-- jobsched:promote
redis.replicate_commands()
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now, 'LIMIT', 0, tonumber(ARGV[1]))
for _, member in ipairs(due) do
  redis.call('ZREM', KEYS[1], member)
  redis.call('LPUSH', KEYS[2], member)
end
return #due
"""

_NEXT_DUE_LUA = """-- jobsched:next_due
redis.replicate_commands()
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local best = nil
for _, key in ipairs(KEYS) do
  local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  if first[2] then
    local score = tonumber(first[2])
    if best == nil or score < best then best = score end
  end
end
if best == nil then return '-1' end
return tostring(math.max(0, best - now))
"""


def _run(redis: Redis, script: str, keys: list[str], args: list) -> object:
    # register_script uses EVALSHA and falls back to EVAL when the server
    # doesn't have the script cached yet (e.g. after a Redis restart).
    return redis.register_script(script)(keys=keys, args=args, client=redis)


def schedule_delayed(redis: Redis, priority: str, payload: str, delay_seconds: float) -> float:
    """Queue *payload* to become ready after *delay_seconds*. Returns the due time.

    Re-scheduling the same payload just moves its due time (no duplicates).
    """
    due = _run(redis, _SCHEDULE_LUA, [delayed_queue_for_priority(priority)], [payload, max(0.0, delay_seconds)])
    return float(due)


def promote_due(redis: Redis, limit: int = PROMOTE_BATCH) -> int:
    """Move due members into their ready lists. Returns how many were promoted."""
    promoted = 0
    for delayed, ready in DELAYED_TO_READY.items():
        promoted += int(_run(redis, _PROMOTE_LUA, [delayed, ready], [limit]))
    return promoted


def seconds_until_next_due(redis: Redis) -> float | None:
    """Seconds until the earliest delayed member is due (0 if overdue), or None if empty."""
    value = float(_run(redis, _NEXT_DUE_LUA, ALL_DELAYED_QUEUES, []))
    return None if value < 0 else value


def delayed_execution_ids(redis: Redis) -> set[str]:
    """Execution ids currently waiting in any delayed set."""
    ids: set[str] = set()
    for key in ALL_DELAYED_QUEUES:
        for member in redis.zrange(key, 0, -1):
            try:
                ids.add(json.loads(member)["execution_id"])
            except (ValueError, KeyError, TypeError):
                continue
    return ids


def delayed_sizes(redis: Redis) -> dict[str, int]:
    return {key: redis.zcard(key) for key in ALL_DELAYED_QUEUES}
