import asyncio
from datetime import datetime, timezone
from enum import Enum
import logging
import threading
import time
from uuid import UUID

import pytest
import pytest_asyncio
from converge import settings
from redis.asyncio import Redis as AsyncRedis

from apphelpers.rest import endpoint as ep
from apphelpers.rest.cache import (
    APICache,
    build_cache_key,
    configure_api_cache,
    reset_api_cache,
)

TEST_NAMESPACE = "test_apicache_unit"


def _redis_params():
    return dict(
        host=settings.SESSIONSDB_HOST,
        port=settings.SESSIONSDB_PORT,
        password=settings.SESSIONSDB_PASSWD,
        db=settings.SESSIONSDB_NO,
    )


async def _clear_namespace(rconn: AsyncRedis, namespace: str = TEST_NAMESPACE):
    keys = await rconn.keys(f"{namespace}:*")
    if keys:
        await rconn.delete(*keys)


@pytest_asyncio.fixture
async def api_cache():
    rconn = AsyncRedis(**_redis_params(), decode_responses=True)
    await rconn.ping()
    await _clear_namespace(rconn)

    logger = logging.getLogger("test_api_cache")
    logger.setLevel(logging.DEBUG)
    cache = configure_api_cache(
        _redis_params(),
        debug=True,
        logger=logger,
        namespace=TEST_NAMESPACE,
    )

    yield cache, rconn

    await cache.close()
    reset_api_cache()
    await _clear_namespace(rconn)
    await rconn.aclose()


def test_decorator_validation():
    with pytest.raises(ValueError, match="ttl"):

        @ep.cache(ttl=0)
        def zero_ttl():
            return 1

    with pytest.raises(ValueError, match="ttl"):

        @ep.cache(ttl=-5)
        def neg_ttl():
            return 1

    with pytest.raises(ValueError, match="lock_timeout"):

        @ep.cache(lock_timeout=0)
        def bad_lock():
            return 1

    with pytest.raises(ValueError, match="wait_timeout"):

        @ep.cache(wait_timeout=-1)
        def bad_wait():
            return 1


def test_unconfigured_cache_raises():
    reset_api_cache()

    @ep.cache(ttl=None)
    def add(a, b):
        return a + b

    with pytest.raises(RuntimeError, match="not configured"):
        add(1, 2)

    with pytest.raises(RuntimeError, match="not configured"):
        add.recompute(1, 2)


def test_canonical_cache_keys():
    @ep.cache(ttl=None)
    def add(a, b=2):
        return a + b

    @ep.cache
    def no_args():
        return "ok"

    @ep.cache(ttl=60, key_prefix="custom_prefix")
    def with_prefix(x):
        return x

    spec_add = add._api_cache_spec
    k1 = build_cache_key(spec_add, (1, 2), {}, namespace=TEST_NAMESPACE)
    k2 = build_cache_key(spec_add, (1,), {"b": 2}, namespace=TEST_NAMESPACE)
    k3 = build_cache_key(spec_add, (), {"b": 2, "a": 1}, namespace=TEST_NAMESPACE)
    k4 = build_cache_key(spec_add, (1,), {}, namespace=TEST_NAMESPACE)
    k_diff = build_cache_key(spec_add, (1, 3), {}, namespace=TEST_NAMESPACE)

    assert k1 == k2 == k3 == k4
    assert k1 != k_diff

    spec_no_args = no_args._api_cache_spec
    assert (
        build_cache_key(spec_no_args, (), {}, namespace=TEST_NAMESPACE)
        == f"{TEST_NAMESPACE}:{no_args.__module__}.{no_args.__qualname__}"
    )

    spec_prefix = with_prefix._api_cache_spec
    assert build_cache_key(spec_prefix, (10,), {}, namespace=TEST_NAMESPACE).startswith(
        f"{TEST_NAMESPACE}:custom_prefix:"
    )


@pytest.mark.asyncio
async def test_sync_direct_call_recompute_and_never_expires(api_cache):
    cache, rconn = api_cache
    state = {"multiplier": 1, "calls": 0}

    @ep.cache(ttl=None)
    def compute(a, b):
        state["calls"] += 1
        return (a + b) * state["multiplier"]

    # First calls for distinct parameter sets compute separately
    assert compute(1, 2) == 3
    assert compute(10, 20) == 30
    assert state["calls"] == 2

    # Subsequent calls hit cache (even with different arg styles)
    assert compute(a=1, b=2) == 3
    assert compute(b=2, a=1) == 3
    assert compute(10, 20) == 30
    assert state["calls"] == 2

    # Redis keys never expire (TTL == -1)
    key_1_2 = cache.cache_key_for(compute, 1, 2)
    key_10_20 = cache.cache_key_for(compute, 10, 20)
    assert await rconn.ttl(key_1_2) == -1
    assert await rconn.ttl(key_10_20) == -1

    # recompute() updates only the targeted argument combination
    state["multiplier"] = 10
    assert compute.recompute(1, 2) == 30
    assert state["calls"] == 3
    assert compute(1, 2) == 30
    assert compute(10, 20) == 30  # Untouched copy!
    assert state["calls"] == 3


@pytest.mark.asyncio
async def test_async_direct_call_and_recompute_overrides_ttl(api_cache):
    cache, rconn = api_cache
    state = {"version": 1, "calls": 0}

    @ep.cache(ttl=3600)
    async def fetch(item_id: int):
        state["calls"] += 1
        return {"item_id": item_id, "version": state["version"]}

    assert await fetch(7) == {"item_id": 7, "version": 1}
    assert await fetch(7) == {"item_id": 7, "version": 1}
    assert state["calls"] == 1

    # Stored key has no Redis expiration even when ttl is specified
    key = cache.cache_key_for(fetch, 7)
    assert await rconn.ttl(key) == -1

    # recompute() overrides the 3600s TTL immediately
    state["version"] = 2
    assert await fetch.recompute(7) == {"item_id": 7, "version": 2}
    assert await fetch(7) == {"item_id": 7, "version": 2}
    assert state["calls"] == 2


@pytest.mark.asyncio
async def test_none_and_complex_json_types(api_cache):
    calls = {"none": 0, "complex": 0}

    class Color(Enum):
        RED = "red"

    @ep.cache(ttl=None)
    async def returns_none():
        calls["none"] += 1
        return None

    @ep.cache(ttl=None)
    async def returns_complex():
        calls["complex"] += 1
        return {
            "dt": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
            "uid": UUID("12345678-1234-5678-1234-567812345678"),
            "color": Color.RED,
        }

    # None is cached distinctly from a miss
    assert await returns_none() is None
    assert await returns_none() is None
    assert calls["none"] == 1

    first = await returns_complex()
    second = await returns_complex()
    assert first == second
    assert first["color"] == "red"
    assert first["uid"] == "12345678-1234-5678-1234-567812345678"
    assert calls["complex"] == 1


@pytest.mark.asyncio
async def test_async_stale_while_revalidate_and_error_resilience(api_cache):
    cache, _ = api_cache
    state = {"value": "v1", "fail": False, "calls": 0}

    @ep.cache(ttl=0.1)
    async def get_status():
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("upstream down")
        return state["value"]

    # Populate cache
    assert await get_status() == "v1"
    assert state["calls"] == 1

    # Wait until stale
    await asyncio.sleep(0.15)
    state["value"] = "v2"

    # Stale hit returns stale value immediately and refreshes in background
    assert await get_status() == "v1"
    await cache.wait_for_background_tasks()
    assert state["calls"] == 2
    assert await get_status() == "v2"

    # Wait until stale again, simulate failure during background refresh
    await asyncio.sleep(0.15)
    state["fail"] = True
    assert await get_status() == "v2"
    await cache.wait_for_background_tasks()
    assert state["calls"] == 3

    # Last-known-good cached value is still preserved and served!
    state["fail"] = False
    assert await get_status() == "v2"
    await cache.wait_for_background_tasks()
    assert await get_status() == "v2"


@pytest.mark.asyncio
async def test_sync_stale_while_revalidate(api_cache):
    state = {"value": "s1", "calls": 0}

    @ep.cache(ttl=0.1)
    def get_sync_status():
        state["calls"] += 1
        return state["value"]

    assert get_sync_status() == "s1"
    assert state["calls"] == 1

    time.sleep(0.15)
    state["value"] = "s2"

    # Immediately returns stale value and spawns background thread
    assert get_sync_status() == "s1"

    # Wait briefly for background thread to store refreshed value
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if get_sync_status() == "s2":
            break
        time.sleep(0.05)

    assert get_sync_status() == "s2"
    assert state["calls"] == 2


@pytest.mark.asyncio
async def test_async_cold_miss_singleflight_wait(api_cache):
    calls = {"count": 0}

    @ep.cache(ttl=None)
    async def slow_compute(x: int):
        calls["count"] += 1
        await asyncio.sleep(0.15)
        return x * 2

    results = await asyncio.gather(*(slow_compute(21) for _ in range(6)))
    assert results == [42] * 6
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_sync_cold_miss_singleflight_wait(api_cache):
    calls = {"count": 0}
    lock = threading.Lock()

    @ep.cache(ttl=None)
    def slow_sync(x: int):
        with lock:
            calls["count"] += 1
        time.sleep(0.15)
        return x * 3

    results: list[int] = []
    errors: list[Exception] = []

    def worker():
        try:
            results.append(slow_sync(10))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert results == [30] * 5
    assert calls["count"] == 1


@pytest.mark.asyncio
async def test_cross_process_wait_until_available(api_cache):
    cache, rconn = api_cache
    calls = {"count": 0}

    @ep.cache(ttl=None, wait_timeout=2.0)
    async def remote_computed(k: str):
        calls["count"] += 1
        return f"local:{k}"

    key = cache.cache_key_for(remote_computed, "abc")
    lock_key = f"{key}:lock"

    # Simulate another worker holding the distributed lock
    await rconn.set(lock_key, "other-worker-token", nx=True, px=5000)

    async def remote_worker():
        await asyncio.sleep(0.15)
        await cache._aset_entry(key, "remote:abc")
        await rconn.delete(lock_key)

    producer = asyncio.create_task(remote_worker())
    result = await remote_computed("abc")
    await producer

    assert result == "remote:abc"
    assert calls["count"] == 0


@pytest.mark.asyncio
async def test_wait_timeout_on_stuck_lock(api_cache):
    cache, rconn = api_cache

    @ep.cache(ttl=None, wait_timeout=0.15)
    async def stuck_fn():
        return "never"

    key = cache.cache_key_for(stuck_fn)
    await rconn.set(f"{key}:lock", "stuck-token", nx=True, px=5000)

    with pytest.raises(TimeoutError):
        await stuck_fn()


@pytest.mark.asyncio
async def test_debug_logs_and_prints_cache_hits(api_cache, capsys, caplog):
    cache, _ = api_cache

    @ep.cache(ttl=60)
    async def greet(name: str):
        return f"hello {name}"

    # Miss: should NOT log/print hit
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert "[APICache HIT]" not in out
    assert not any("[APICache HIT]" in rec.message for rec in caplog.records)

    # Hit with debug=True: MUST both log and print
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert "[APICache HIT]" in out
    assert "greet" in out
    assert any("[APICache HIT]" in rec.message for rec in caplog.records)

    # Hit with debug=False: neither logs nor prints
    cache.debug = False
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert out == ""
    assert not caplog.records


@pytest.mark.asyncio
async def test_explicit_precompute_and_periodic_refresher(api_cache):
    cache, _ = api_cache
    state = {"counter": 0}

    @ep.cache(ttl=0.12)
    async def get_counter(label: str):
        state["counter"] += 1
        return {"label": label, "value": state["counter"]}

    @ep.cache(ttl=None)
    async def no_ttl_fn():
        return "static"

    # periodic=True without ttl or interval must fail fast
    with pytest.raises(ValueError, match="Periodic refresh requires"):
        await cache.precompute(no_ttl_fn, periodic=True)

    # Precompute populates cache before any request arrives
    initial = await cache.precompute(get_counter, "hits", periodic=True)
    assert initial == {"label": "hits", "value": 1}

    # Calling precompute again with force=False skips redundant work
    again = await cache.precompute(get_counter, "hits")
    assert again == {"label": "hits", "value": 1}
    assert state["counter"] == 1

    # Calling precompute with force=True recomputes immediately
    forced = await cache.precompute(get_counter, "hits", force=True)
    assert forced == {"label": "hits", "value": 2}
    assert state["counter"] == 2

    # Start periodic refresher: value refreshes independently without incoming calls
    async with cache.lifespan():
        await asyncio.sleep(0.32)
        await cache.wait_for_background_tasks()
        latest = await get_counter("hits")
        assert latest["value"] > 2


@pytest.mark.asyncio
async def test_accepts_existing_redis_client():
    rconn = AsyncRedis(**_redis_params(), decode_responses=True)
    ns = f"{TEST_NAMESPACE}_client"
    await _clear_namespace(rconn, ns)
    cache = APICache(rconn, namespace=ns)

    @ep.cache(ttl=None)
    async def ping_async():
        return "pong"

    @ep.cache(ttl=None)
    def ping_sync(n: int):
        return n + 1

    try:
        res = await cache.aget_or_compute(
            ping_async._api_cache_spec, ping_async.__wrapped__, (), {}
        )
        assert res == "pong"
        sync_res = cache.get_or_compute(
            ping_sync._api_cache_spec, ping_sync.__wrapped__, (41,), {}
        )
        assert sync_res == 42
    finally:
        await cache.close()
        # Caller-owned client must remain usable after cache.close()
        assert await rconn.ping() is True
        await _clear_namespace(rconn, ns)
        await rconn.aclose()
