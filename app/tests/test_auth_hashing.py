"""Password hashing must never block the API's event loop.

bcrypt costs ~200ms of CPU per hash. If register/login ran it directly inside
the async handler, every other request handled by that process would stall
while it hashed (found by the load test: other endpoints' p99 rose to 2-3.6s
during a burst of sign-ups).

Each test swaps the hash function for a deliberately BLOCKING 0.5s stand-in,
fires the request, and meanwhile measures how late a 10ms heartbeat coroutine
on the same event loop wakes up. With hashing off-loaded to a thread the loop
keeps ticking; with hashing on the loop the heartbeat stalls for ~0.5s.
"""

import asyncio
import time
from unittest.mock import patch

import httpx
import pytest
from db.session import get_db

from tests.async_test_helpers import SyncToAsyncSessionWrapper
from tests.conftest import FakeRedis

BLOCK_SECONDS = 0.5
TICK = 0.01


def _blocking(*args, **kwargs):
    time.sleep(BLOCK_SECONDS)  # stands in for CPU-bound bcrypt
    return "$2b$12$" + "x" * 53 if len(args) == 1 else True


@pytest.fixture
async def api(db):
    from main import app

    async def override_get_db():
        yield SyncToAsyncSessionWrapper(db)

    app.dependency_overrides[get_db] = override_get_db
    with patch("main.redis_client", FakeRedis()):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
    app.dependency_overrides.clear()


async def _max_loop_stall(request_coro) -> tuple[float, httpx.Response]:
    """Run the request while a heartbeat ticks every TICK; return the worst lateness."""
    stall = 0.0
    done = asyncio.Event()

    async def heartbeat():
        nonlocal stall
        while not done.is_set():
            t = time.perf_counter()
            await asyncio.sleep(TICK)
            stall = max(stall, time.perf_counter() - t - TICK)

    hb = asyncio.create_task(heartbeat())
    await asyncio.sleep(TICK * 3)  # let the heartbeat start
    try:
        response = await request_coro
    finally:
        done.set()
        await hb
    return stall, response


async def test_register_does_not_block_the_event_loop(api):
    with patch("api.auth.hash_password", side_effect=_blocking):
        stall, r = await _max_loop_stall(api.post("/api/v1/auth/register", json={
            "username": "loopsafe", "email": "loopsafe@example.com", "password": "LoopSafe1"}))
    assert r.status_code == 200, r.text
    assert stall < BLOCK_SECONDS / 2, f"event loop stalled {stall:.2f}s while hashing"


async def test_login_does_not_block_the_event_loop(api):
    await api.post("/api/v1/auth/register", json={
        "username": "loopsafe2", "email": "loopsafe2@example.com", "password": "LoopSafe1"})
    with patch("api.auth.verify_password", side_effect=_blocking):
        stall, r = await _max_loop_stall(api.post("/api/v1/auth/login", json={
            "username": "loopsafe2", "password": "LoopSafe1"}))
    assert r.status_code == 200, r.text
    assert stall < BLOCK_SECONDS / 2, f"event loop stalled {stall:.2f}s while verifying"


async def test_real_bcrypt_still_round_trips(api):
    """No mocks: register then log in with the real hash functions."""
    r = await api.post("/api/v1/auth/register", json={
        "username": "realhash", "email": "realhash@example.com", "password": "RealHash1"})
    assert r.status_code == 200
    ok = await api.post("/api/v1/auth/login", json={"username": "realhash", "password": "RealHash1"})
    bad = await api.post("/api/v1/auth/login", json={"username": "realhash", "password": "WrongPass1"})
    assert ok.status_code == 200 and bad.status_code == 401


async def test_unknown_username_also_runs_a_password_check(api):
    """No timing shortcut: an unknown user costs one bcrypt check too (vs. a dummy hash)."""
    from api.auth import verify_password as real_verify

    calls = []

    def spy(plain, hashed):
        calls.append(hashed)
        return real_verify(plain, hashed)

    with patch("api.auth.verify_password", side_effect=spy):
        r = await api.post("/api/v1/auth/login", json={"username": "nobody_here", "password": "Whatever1"})
    assert r.status_code == 401
    assert len(calls) == 1 and calls[0].startswith("$2"), "unknown user must still run a real bcrypt check"


async def test_unknown_user_and_wrong_password_take_similar_time(api):
    await api.post("/api/v1/auth/register", json={
        "username": "timing1", "email": "timing1@example.com", "password": "Timing123"})

    async def median_ms(username):
        times = []
        for _ in range(5):
            t = time.perf_counter()
            r = await api.post("/api/v1/auth/login", json={"username": username, "password": "WrongPass9"})
            times.append((time.perf_counter() - t) * 1000)
            assert r.status_code == 401
        return sorted(times)[2]

    await median_ms("no_such_user")  # warm-up: builds the dummy hash once
    unknown, wrong = await median_ms("no_such_user"), await median_ms("timing1")
    # Before the fix: unknown ~ a few ms, wrong password ~ 200ms.
    assert unknown > wrong * 0.5, f"unknown={unknown:.0f}ms wrong-password={wrong:.0f}ms"
