"""Tests for warm pod acquisition without a live Kubernetes cluster."""

import asyncio

import pytest

from src.services.kubernetes.models import PodHandle, PodStatus, PoolConfig, PooledPod
from src.services.kubernetes.pool import PodPool


@pytest.fixture
def pool():
    return PodPool(PoolConfig(language="py", image="python", pool_size=1), namespace="test")


def add_warm_pod(pool):
    handle = PodHandle(name="worker", namespace="test", uid="ready", language="py", status=PodStatus.WARM)
    pool._pods[handle.uid] = PooledPod(handle=handle, language="py")
    pool._available.put_nowait(handle.uid)
    return handle


@pytest.mark.asyncio
async def test_acquire_skips_removed_pods(pool):
    pool._available.put_nowait("removed-1")
    pool._available.put_nowait("removed-2")
    handle = add_warm_pod(pool)

    assert await pool.acquire("session") is handle
    assert handle.status == PodStatus.EXECUTING
    assert handle.session_id == "session"
    assert pool._session_pods == {"session": handle.uid}
    assert pool._available.empty()


@pytest.mark.asyncio
async def test_acquire_waits_for_replenishment_after_removed_pod(pool):
    pool._available.put_nowait("removed")
    acquiring = asyncio.create_task(pool.acquire("session", timeout=1))
    await asyncio.sleep(0)

    async with pool._lock:
        handle = add_warm_pod(pool)

    assert await acquiring is handle


@pytest.mark.asyncio
async def test_acquire_does_not_restart_timeout_for_stale_entries(pool, monkeypatch):
    pool._available.put_nowait("removed")
    handle = add_warm_pod(pool)
    loop = asyncio.get_running_loop()
    now = loop.time()
    get = pool._available.get

    async def get_at_deadline():
        nonlocal now
        uid = await get()
        now += 10
        return uid

    # Simulate the first wait consuming the full budget without sleeping.
    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr(pool._available, "get", get_at_deadline)
    assert await pool.acquire("session", timeout=10) is None
    assert pool._available.get_nowait() == handle.uid
    assert not pool._session_pods


@pytest.mark.asyncio
async def test_duplicate_entry_cannot_reassign_an_active_pod(pool):
    handle = add_warm_pod(pool)
    pool._available.put_nowait(handle.uid)
    assert await pool.acquire("first") is handle
    acquiring = asyncio.create_task(pool.acquire("second", timeout=1))
    await asyncio.sleep(0)
    assert handle.session_id == "first"
    await pool.release(handle, destroy=False)
    assert await acquiring is handle
    assert handle.session_id == "second"
    assert pool._available.empty()


@pytest.mark.asyncio
async def test_acquire_returns_uid_when_lock_wait_times_out(pool):
    handle = add_warm_pod(pool)
    async with pool._lock:
        async with asyncio.timeout(1):
            assert await pool.acquire("blocked", timeout=0.02) is None

    assert not pool._session_pods
    assert await pool.acquire("next") is handle


@pytest.mark.asyncio
async def test_cancelled_lock_wait_returns_uid(pool):
    handle = add_warm_pod(pool)
    async with pool._lock:
        acquiring = asyncio.create_task(pool.acquire("cancelled"))
        await asyncio.sleep(0)
        assert pool._available.empty()
        acquiring.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquiring

    assert not pool._session_pods
    assert pool._available.get_nowait() == handle.uid
