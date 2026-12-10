"""Shared synchronous Redis client.

Timeouts and retries are set explicitly instead of relying on redis-py
defaults, which changed between major versions (redis-py 8 added a 5s
socket timeout and retries timed-out commands up to 10 times):

* socket_timeout - no command we send blocks server-side (the worker polls
  with non-blocking RPOPLPUSH), so any read slower than this means Redis or
  the network is unhealthy. Fail and let the caller back off.
* retry - at most ONE retry, and only for connection errors (typically a
  stale pooled connection). Timed-out commands are NOT retried: the server
  may already have executed them, and blindly retrying LPUSH/RPOPLPUSH can
  enqueue or move a task twice, while repeated 5-10s retries turn a Redis
  hiccup into a long stall for every caller.
* health_check_interval - PING connections idle longer than this before
  reuse, so connections silently dropped by NAT/load balancers are replaced
  instead of failing the next command.
"""

import os

import redis
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.retry import Retry

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/1")
REDIS_SOCKET_TIMEOUT = float(os.getenv("REDIS_SOCKET_TIMEOUT", "5"))
REDIS_CONNECT_TIMEOUT = float(os.getenv("REDIS_CONNECT_TIMEOUT", "5"))
REDIS_HEALTH_CHECK_INTERVAL = int(os.getenv("REDIS_HEALTH_CHECK_INTERVAL", "30"))


def build_retry_policy() -> Retry:
    return Retry(
        ExponentialBackoff(cap=0.5, base=0.05),
        retries=1,
        supported_errors=(RedisConnectionError,),
    )


redis_client = redis.Redis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_timeout=REDIS_SOCKET_TIMEOUT,
    socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
    health_check_interval=REDIS_HEALTH_CHECK_INTERVAL,
    retry_on_timeout=False,
    retry=build_retry_policy(),
)
