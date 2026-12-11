import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
import threading
import time
from typing import Annotated, Optional
from uuid import UUID

from converge import settings
import pytest
import pytest_asyncio
from redis import Redis as SyncRedis
from redis.asyncio import Redis as AsyncRedis

from apphelpers.rest import endpoint as ep
from apphelpers.rest.cache import (
    MAX_PARAMS_BYTES,
    APICache,
    RedisError,
    atick,
    build_cache_key,
    configure_api_cache,
    get_api_cache,
    reset_api_cache,
    tick,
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
    reset_api_cache(clear_registry=True)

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
    reset_api_cache(clear_registry=True)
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

    with pytest.raises(ValueError, match="idle_ttl"):

        @ep.cache(idle_ttl=0)
        def bad_idle():
            return 1

    with pytest.raises(ValueError, match="lock_timeout"):

        @ep.cache(lock_timeout=0)
        def bad_lock():
            return 1

    with pytest.raises(ValueError, match="wait_timeout"):

        @ep.cache(wait_timeout=-1)
        def bad_wait():
            return 1

    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="max_entries"):

            @ep.cache(ttl=60, max_entries=bad)
            def bad_max(x: int):
                return x

    with pytest.raises(ValueError, match="requires idle_ttl"):

        @ep.cache(ttl=None)
        def never_cleaned(x: int):
            return x

    # Zero-argument functions have a single entry, so ttl=None alone is fine
    @ep.cache
    def singleton():
        return 1

    @ep.cache(ttl=60, max_entries=None)
    def uncapped(x: int):
        return x


class Color(Enum):
    RED = "red"
    BLUE = "blue"


@dataclass
class FakeUser:
    id: int
    sid: str


def test_rejects_non_json_safe_params():
    @ep.cache(ttl=60)
    def allowed(
        a: int,
        b: str,
        c: Optional[float],
        d: bool,
        e: Color,
        f: list[int],
        g: dict[str, list[str]],
        h: Annotated[int, "injected by a dependency"],
        i: int | None = None,
    ):
        return a

    def rejected(annotation_src: str, reason: str):
        namespace: dict = {}
        exec(
            f"def fn(x{annotation_src}):\n    return 1",
            {**globals(), "FakeUser": FakeUser},
            namespace,
        )
        with pytest.raises(TypeError, match=reason):
            ep.cache(ttl=60)(namespace["fn"])

    rejected(": FakeUser", "parameter 'x' has type FakeUser")
    rejected("", "has no type annotation")
    rejected(": dict", "bare dict")
    rejected(": dict[int, str]", "non-str keys")
    rejected(": list", "bare list")
    rejected(": list[FakeUser]", "FakeUser")
    rejected(": Optional[bytes]", "bytes")
    rejected(": Annotated[FakeUser, 'dep']", "FakeUser")

    with pytest.raises(TypeError, match="args"):

        @ep.cache(ttl=60)
        def var_args(*args: int):
            return args


def test_unconfigured_cache_raises():
    reset_api_cache()

    @ep.cache(ttl=60)
    def add(a: int, b: int):
        return a + b

    with pytest.raises(RuntimeError, match="not configured"):
        add(1, 2)

    with pytest.raises(RuntimeError, match="not configured"):
        add.recompute(1, 2)

    with pytest.raises(RuntimeError, match="not configured"):
        add.stats(1, 2)

    with pytest.raises(RuntimeError, match="not configured"):
        add.delete(1, 2)


def test_canonical_cache_keys():
    @ep.cache(ttl=60)
    def add(a: int, b: int = 2):
        return a + b

    @ep.cache
    def no_args():
        return "ok"

    @ep.cache(ttl=60, key_prefix="custom_prefix")
    def with_prefix(x: int):
        return x

    spec_add = add._api_cache_spec
    k1, p1 = build_cache_key(spec_add, (1, 2), {}, namespace=TEST_NAMESPACE)
    k2, p2 = build_cache_key(spec_add, (1,), {"b": 2}, namespace=TEST_NAMESPACE)
    k3, p3 = build_cache_key(spec_add, (), {"b": 2, "a": 1}, namespace=TEST_NAMESPACE)
    k4, p4 = build_cache_key(spec_add, (1,), {}, namespace=TEST_NAMESPACE)
    k_diff, _ = build_cache_key(spec_add, (1, 3), {}, namespace=TEST_NAMESPACE)

    assert k1 == k2 == k3 == k4
    assert p1 == p2 == p3 == p4 == '{"a":1,"b":2}'
    assert k1 != k_diff

    spec_no_args = no_args._api_cache_spec
    k_no_args, p_no_args = build_cache_key(
        spec_no_args, (), {}, namespace=TEST_NAMESPACE
    )
    assert k_no_args == f"{TEST_NAMESPACE}:{no_args.__module__}.{no_args.__qualname__}"
    assert p_no_args == "{}"

    spec_prefix = with_prefix._api_cache_spec
    k_pref, _ = build_cache_key(spec_prefix, (10,), {}, namespace=TEST_NAMESPACE)
    assert k_pref.startswith(f"{TEST_NAMESPACE}:custom_prefix:")


@pytest.mark.asyncio
async def test_sync_direct_call_stats_recompute_and_never_expires(api_cache):
    cache, rconn = api_cache
    state = {"multiplier": 1, "calls": 0}

    @ep.cache(ttl=None, idle_ttl=3600)
    def compute(a: int, b: int):
        state["calls"] += 1
        return (a + b) * state["multiplier"]

    assert compute.stats(1, 2) is None

    # First calls compute and initialize hits == 0
    assert compute(1, 2) == 3
    assert compute(10, 20) == 30
    assert state["calls"] == 2
    assert compute.stats(1, 2)["hits"] == 0
    assert compute.stats(10, 20)["hits"] == 0

    # Cache hits increment hit count
    assert compute(a=1, b=2) == 3
    assert compute(b=2, a=1) == 3
    assert compute(10, 20) == 30
    assert state["calls"] == 2
    assert compute.stats(1, 2)["hits"] == 2
    assert compute.stats(10, 20)["hits"] == 1

    # Calling stats() with no args on parameterized fn summarizes all copies
    summary = compute.stats()
    assert summary["count"] == 2
    assert summary["total_hits"] == 3

    # Redis keys never expire (TTL == -1)
    assert await rconn.ttl(cache.cache_key_for(compute, 1, 2)) == -1
    assert await rconn.ttl(cache.cache_key_for(compute, 10, 20)) == -1

    # recompute() updates only (1, 2) and clears its stats
    state["multiplier"] = 10
    assert compute.recompute(1, 2) == 30
    assert state["calls"] == 3
    assert compute.stats(1, 2)["hits"] == 0
    assert compute.stats(10, 20)["hits"] == 1  # Untouched copy!
    assert compute(1, 2) == 30
    assert compute.stats(1, 2)["hits"] == 1
    assert compute(10, 20) == 30
    assert state["calls"] == 3


@pytest.mark.asyncio
async def test_zero_arg_stats_and_safe_delete(api_cache):
    state = {"calls": 0}

    @ep.cache(ttl=None)
    def summary():
        state["calls"] += 1
        return {"calls": state["calls"]}

    # Uncached
    assert summary.stats() is None
    assert summary.delete() is False

    # First call builds cache with hits == 0
    assert summary() == {"calls": 1}
    st = summary.stats()
    assert st is not None
    assert st["hits"] == 0
    assert st["params"] == {}

    # delete() succeeds when hits == 0 and does NOT rebuild
    assert summary.delete() is True
    assert summary.stats() is None
    assert state["calls"] == 1

    # Rebuild on next request, then record a cache hit
    assert summary() == {"calls": 2}
    assert summary() == {"calls": 2}
    assert summary.stats()["hits"] == 1

    # delete() refuses to delete when hits > 0
    assert summary.delete() is False
    assert summary.stats()["hits"] == 1

    # force=True overrides the zero-hit guard
    assert summary.delete(force=True) is True
    assert summary.stats() is None


@pytest.mark.asyncio
async def test_parameterized_bulk_delete_only_deletes_zero_hit_copies(api_cache):
    @ep.cache(ttl=None, idle_ttl=3600)
    async def fetch(item_id: int):
        return {"id": item_id}

    # Build two copies; only item 1 gets a cache hit
    await fetch(1)
    await fetch(1)  # hits == 1
    await fetch(2)  # hits == 0

    assert (await fetch.stats(1))["hits"] == 1
    assert (await fetch.stats(2))["hits"] == 0

    # Single-key delete respects zero-hit rule
    assert await fetch.delete(1) is False
    assert await fetch.stats(1) is not None

    # Bulk delete() deletes only item 2 (hits == 0)
    deleted_count = await fetch.delete()
    assert deleted_count == 1
    assert await fetch.stats(1) is not None
    assert await fetch.stats(2) is None

    # Per-function index set stays pruned (no stale keys left behind)
    cache, rconn = api_cache
    idx_key = f"{TEST_NAMESPACE}:_idx_:{fetch._api_cache_spec.func_id}"
    members = await rconn.smembers(idx_key)
    assert members == {cache.cache_key_for(fetch, 1)}

    # Deleting directly in Redis self-heals the index on next stats() call
    await rconn.delete(cache.cache_key_for(fetch, 1))
    summary = await fetch.stats()
    assert summary["count"] == 0
    assert await rconn.smembers(idx_key) == set()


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

    assert await returns_none() is None
    assert await returns_none() is None
    assert calls["none"] == 1
    assert (await returns_none.stats())["hits"] == 1

    first = await returns_complex()
    second = await returns_complex()
    assert first == second
    assert first["color"] == "red"
    assert first["uid"] == "12345678-1234-5678-1234-567812345678"
    assert calls["complex"] == 1


@pytest.mark.asyncio
async def test_atick_rebuilds_active_entries_and_deletes_unused_entries(api_cache):
    state = {"version": 1, "calls": 0}

    @ep.cache(ttl=0.1)
    async def report(kind: str):
        state["calls"] += 1
        return {"kind": kind, "version": state["version"]}

    @ep.cache(ttl=None)
    async def static_cfg():
        return {"env": "prod"}

    @ep.cache(ttl=None, idle_ttl=0.1)
    async def idle_opt():
        return {"temp": True}

    # Build active ("sales": 1 hit), unused ("unused": 0 hits), static, and idle_opt
    assert await report("sales") == {"kind": "sales", "version": 1}
    assert await report("sales") == {"kind": "sales", "version": 1}  # hits == 1
    assert await report("unused") == {"kind": "unused", "version": 1}  # hits == 0
    assert await static_cfg() == {"env": "prod"}
    assert await idle_opt() == {"temp": True}

    # Before TTL elapses: tick does nothing
    early = await atick()
    assert early["rebuilt"] == 0
    assert early["deleted"] == 0

    # After TTL elapses:
    # - "sales" (hits == 1) is rebuilt and its hits reset to 0
    # - "unused" (hits == 0) is auto-deleted without rebuilding
    # - static_cfg (ttl=None, idle_ttl=None) is untouched
    # - idle_opt (ttl=None, idle_ttl=0.1, hits == 0) is auto-deleted
    await asyncio.sleep(0.15)
    state["version"] = 2

    # Request arriving before tick still gets cached value immediately (Option 2)
    assert await report("sales") == {"kind": "sales", "version": 1}
    assert (await report.stats("sales"))["hits"] == 2

    res = await atick()
    assert res["rebuilt"] == 1
    assert res["deleted"] == 2
    assert res["errors"] == 0

    assert (await report.stats("sales"))["hits"] == 0
    assert await report.stats("unused") is None
    assert await static_cfg.stats() is not None
    assert await idle_opt.stats() is None
    assert await report("sales") == {"kind": "sales", "version": 2}

    # Next cycle with zero hits on "sales" auto-deletes it too!
    await report.recompute("sales")  # reset hits to 0
    await asyncio.sleep(0.15)
    res2 = await atick()
    assert res2["deleted"] == 1
    assert await report.stats("sales") is None


def test_sync_tick_for_celery_handles_sync_async_and_db_wrapper():
    rconn_params = _redis_params()
    rconn = SyncRedis(**rconn_params, decode_responses=True)
    existing_keys = rconn.keys(f"{TEST_NAMESPACE}:*")
    if existing_keys:
        rconn.delete(*existing_keys)
    reset_api_cache(clear_registry=True)

    wrapped_calls = {"count": 0}
    state = {"v": 1}

    def dummy_db_wrapper(fn):
        if asyncio.iscoroutinefunction(fn):

            async def async_tx(*a, **kw):
                wrapped_calls["count"] += 1
                return await fn(*a, **kw)

            return async_tx

        def sync_tx(*a, **kw):
            wrapped_calls["count"] += 1
            return fn(*a, **kw)

        return sync_tx

    cache = configure_api_cache(
        rconn_params,
        namespace=TEST_NAMESPACE,
        db_wrapper=dummy_db_wrapper,
    )

    try:

        @ep.cache(ttl=0.1)
        def sync_fn(x: int):
            return {"x": x, "v": state["v"]}

        @ep.cache(ttl=0.1)
        async def async_fn(y: int):
            return {"y": y, "v": state["v"]}

        assert sync_fn(1) == {"x": 1, "v": 1}
        assert sync_fn(1) == {"x": 1, "v": 1}  # hit
        assert asyncio.run(async_fn(2)) == {"y": 2, "v": 1}
        assert asyncio.run(async_fn(2)) == {"y": 2, "v": 1}  # hit

        time.sleep(0.15)
        state["v"] = 2

        summary = tick()
        assert summary["rebuilt"] == 2
        assert summary["errors"] == 0
        assert wrapped_calls["count"] == 2

        assert sync_fn(1) == {"x": 1, "v": 2}
        assert asyncio.run(async_fn(2)) == {"y": 2, "v": 2}
    finally:
        asyncio.run(cache.close())
        reset_api_cache(clear_registry=True)
        cleanup_keys = rconn.keys(f"{TEST_NAMESPACE}:*")
        if cleanup_keys:
            rconn.delete(*cleanup_keys)
        rconn.close()


@pytest.mark.asyncio
async def test_atick_preserves_cache_on_rebuild_error(api_cache):
    state = {"fail": False}

    @ep.cache(ttl=0.1)
    async def flaky():
        if state["fail"]:
            raise RuntimeError("db error")
        return "good"

    assert await flaky() == "good"
    assert await flaky() == "good"  # hits == 1

    await asyncio.sleep(0.15)
    state["fail"] = True

    res = await atick()
    assert res["errors"] == 1
    assert res["rebuilt"] == 0
    # Last-known-good value remains intact
    assert await flaky() == "good"


@pytest.mark.asyncio
async def test_async_cold_miss_singleflight_wait(api_cache):
    calls = {"count": 0}

    @ep.cache(ttl=None, idle_ttl=3600)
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

    @ep.cache(ttl=None, idle_ttl=3600)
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
async def test_cross_process_wait_and_timeout(api_cache):
    cache, rconn = api_cache
    calls = {"count": 0}

    @ep.cache(ttl=None, idle_ttl=3600, wait_timeout=2.0)
    async def remote_computed(k: str):
        calls["count"] += 1
        return f"local:{k}"

    key = cache.cache_key_for(remote_computed, "abc")
    lock_key = f"{key}:lock"
    await rconn.set(lock_key, "other-worker-token", nx=True, px=5000)

    async def remote_worker():
        await asyncio.sleep(0.15)
        await cache._awrite_entry(key, "remote:abc", '{"k":"abc"}')
        await rconn.delete(lock_key)

    producer = asyncio.create_task(remote_worker())
    result = await remote_computed("abc")
    await producer
    assert result == "remote:abc"
    assert calls["count"] == 0

    @ep.cache(ttl=None, wait_timeout=0.15)
    async def stuck_fn():
        return "never"

    skey = cache.cache_key_for(stuck_fn)
    await rconn.set(f"{skey}:lock", "stuck-token", nx=True, px=5000)
    with pytest.raises(TimeoutError):
        await stuck_fn()


@pytest.mark.asyncio
async def test_debug_logs_and_prints_cache_hits(api_cache, capsys, caplog):
    cache, _ = api_cache

    @ep.cache(ttl=60)
    async def greet(name: str):
        return f"hello {name}"

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert "[APICache HIT]" not in out
    assert not any("[APICache HIT]" in rec.message for rec in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert "[APICache HIT]" in out
    assert "greet" in out
    assert any("[APICache HIT]" in rec.message for rec in caplog.records)

    cache.debug = False
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="test_api_cache"):
        assert await greet("alice") == "hello alice"
    out = capsys.readouterr().out
    assert out == ""
    assert not caplog.records


@pytest.mark.asyncio
async def test_accepts_existing_redis_client():
    rconn = AsyncRedis(**_redis_params(), decode_responses=True)
    ns = f"{TEST_NAMESPACE}_client"
    await _clear_namespace(rconn, ns)
    cache = APICache(rconn, namespace=ns)

    @ep.cache(ttl=None)
    async def ping_async():
        return "pong"

    @ep.cache(ttl=None, idle_ttl=3600)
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
        assert await rconn.ping() is True
        await _clear_namespace(rconn, ns)
        await rconn.aclose()


@pytest.mark.asyncio
async def test_async_max_entries_serves_new_params_uncached(api_cache, caplog):
    cache, rconn = api_cache
    calls = {"count": 0}

    @ep.cache(ttl=60, max_entries=2)
    async def fetch(item_id: int):
        calls["count"] += 1
        return {"id": item_id}

    assert await fetch(1) == {"id": 1}
    assert await fetch(2) == {"id": 2}
    assert calls["count"] == 2

    # Cap reached: a new combination is computed every time and never stored
    with caplog.at_level(logging.WARNING, logger="test_api_cache"):
        assert await fetch(3) == {"id": 3}
        assert await fetch(3) == {"id": 3}
    assert calls["count"] == 4
    assert await fetch.stats(3) is None
    warnings = [r for r in caplog.records if "max_entries=2" in r.message]
    assert len(warnings) == 1  # rate limited

    # Existing entries keep being served and refreshed
    assert await fetch(1) == {"id": 1}
    assert calls["count"] == 4
    assert await fetch.recompute(2) == {"id": 2}
    assert (await fetch.stats())["count"] == 2

    # Freeing a slot lets the next combination in
    assert await fetch.delete(2) is True
    assert await fetch(3) == {"id": 3}
    assert await fetch.stats(3) is not None
    idx_key = f"{TEST_NAMESPACE}:_idx_:{fetch._api_cache_spec.func_id}"
    assert await rconn.scard(idx_key) == 2


@pytest.mark.asyncio
async def test_sync_max_entries_serves_new_params_uncached(api_cache):
    calls = {"count": 0}

    @ep.cache(ttl=60, max_entries=1)
    def double(x: int):
        calls["count"] += 1
        return x * 2

    assert double(1) == 2
    assert double(2) == 4
    assert double(2) == 4
    assert calls["count"] == 3
    assert double.stats(2) is None
    assert double(1) == 2
    assert calls["count"] == 3
    assert double.recompute(2) == 4
    assert double.stats(2) is None


@pytest.mark.asyncio
async def test_unlimited_max_entries(api_cache):
    @ep.cache(ttl=60, max_entries=None)
    async def ident(x: int):
        return x

    for i in range(5):
        await ident(i)
    assert (await ident.stats())["count"] == 5


@pytest.mark.asyncio
async def test_oversized_params_are_served_uncached(api_cache):
    calls = {"count": 0}

    @ep.cache(ttl=60)
    async def echo(text: str):
        calls["count"] += 1
        return len(text)

    @ep.cache(ttl=60)
    def echo_sync(text: str):
        calls["count"] += 1
        return len(text)

    big = "x" * (MAX_PARAMS_BYTES + 1)
    assert await echo(big) == len(big)
    assert await echo(big) == len(big)
    assert echo_sync(big) == len(big)
    assert calls["count"] == 3
    assert (await echo.stats())["count"] == 0
    assert await echo.recompute(big) == len(big)
    assert (await echo.stats())["count"] == 0


@pytest.mark.asyncio
async def test_redis_unavailable_falls_back_to_compute(caplog):
    reset_api_cache(clear_registry=True)
    logger = logging.getLogger("test_api_cache_down")
    cache = configure_api_cache(
        dict(host="127.0.0.1", port=1, socket_connect_timeout=0.2),
        logger=logger,
        namespace=TEST_NAMESPACE,
    )
    calls = {"count": 0}

    @ep.cache(ttl=60)
    async def fetch(item_id: int):
        calls["count"] += 1
        return {"id": item_id}

    @ep.cache(ttl=60)
    def fetch_sync(item_id: int):
        calls["count"] += 1
        return {"id": item_id}

    try:
        with caplog.at_level(logging.WARNING, logger="test_api_cache_down"):
            assert await fetch(1) == {"id": 1}  # waits for redis-py's retries
            started = time.monotonic()
            # Circuit breaker: later calls skip Redis entirely
            assert await fetch(1) == {"id": 1}
            assert fetch_sync(2) == {"id": 2}
            assert time.monotonic() - started < 0.1
        assert calls["count"] == 3
        redis_warnings = [r for r in caplog.records if "Redis error" in r.message]
        assert len(redis_warnings) == 1
    finally:
        await cache.close()
        reset_api_cache(clear_registry=True)


@pytest.mark.asyncio
async def test_failed_cache_write_still_returns_result(api_cache, monkeypatch):
    cache, _ = api_cache

    async def broken_awrite(*args, **kwargs):
        raise RedisError("write failed")

    def broken_write(*args, **kwargs):
        raise RedisError("write failed")

    monkeypatch.setattr(cache, "_awrite_entry", broken_awrite)
    monkeypatch.setattr(cache, "_write_entry", broken_write)

    @ep.cache(ttl=60)
    async def fetch(item_id: int):
        return {"id": item_id}

    @ep.cache(ttl=60)
    def fetch_sync(item_id: int):
        return {"id": item_id}

    assert await fetch(1) == {"id": 1}
    assert fetch_sync(1) == {"id": 1}


@pytest.mark.asyncio
async def test_tick_rebuild_restores_param_types(api_cache):
    seen = []

    @ep.cache(ttl=0.1)
    async def paint(color: Color, scale: float):
        seen.append((color, scale))
        return {"color": color, "scale": scale}

    assert await paint(Color.BLUE, 2) == {"color": "blue", "scale": 2}
    assert await paint(Color.BLUE, 2) == {"color": "blue", "scale": 2}  # hit
    await asyncio.sleep(0.15)

    res = await atick()
    assert res == {"checked": 1, "rebuilt": 1, "deleted": 0, "skipped": 0, "errors": 0}
    assert seen[-1] == (Color.BLUE, 2.0)
    assert isinstance(seen[-1][0], Color)


@pytest.mark.asyncio
async def test_compute_fn_registry_is_shared_across_cache_instances(api_cache):
    cache, _ = api_cache
    wrapped_calls = {"count": 0}

    @ep.cache(ttl=0.1)
    async def report(kind: str):
        return {"kind": kind}

    def with_tx(fn):
        async def wrapped(*args, **kwargs):
            wrapped_calls["count"] += 1
            return await fn(*args, **kwargs)

        return wrapped

    cache.register_compute_fn(report._api_cache_spec, with_tx(report.__wrapped__))
    await report("a")
    await report("a")  # hit

    # A cache configured later (e.g. in a Celery worker) reuses the registration
    new_cache = configure_api_cache(_redis_params(), namespace=TEST_NAMESPACE)
    assert get_api_cache() is new_cache
    await asyncio.sleep(0.15)
    res = await atick()
    assert res["rebuilt"] == 1
    # Direct calls compute with the raw function; tick uses the registered one
    assert wrapped_calls["count"] == 1
    await new_cache.close()


@pytest.mark.asyncio
async def test_redis_errors_trip_circuit_breaker(api_cache, monkeypatch):
    cache, _ = api_cache
    attempts = {"async": 0, "sync": 0}

    async def failing_ahit(key):
        attempts["async"] += 1
        raise RedisError("down")

    def failing_hit(key):
        attempts["sync"] += 1
        raise RedisError("down")

    monkeypatch.setattr(cache, "_ahit_and_get", failing_ahit)
    monkeypatch.setattr(cache, "_hit_and_get", failing_hit)

    @ep.cache(ttl=60)
    async def fetch(item_id: int):
        return {"id": item_id}

    @ep.cache(ttl=60)
    def fetch_sync(item_id: int):
        return {"id": item_id}

    assert await fetch(1) == {"id": 1}
    assert await fetch(2) == {"id": 2}
    assert fetch_sync(3) == {"id": 3}
    assert attempts == {"async": 1, "sync": 0}

    # Once the retry interval passes, Redis is tried again
    cache._redis_down_until = 0.0
    assert fetch_sync(3) == {"id": 3}
    assert attempts == {"async": 1, "sync": 1}


def test_sync_tick_reuses_one_event_loop_for_async_compute():
    """Async DB pools are loop-bound: every rebuild, in every tick, must run on
    the same loop (asyncio.run per entry broke the second rebuild)."""
    rconn = SyncRedis(**_redis_params(), decode_responses=True)
    reset_api_cache(clear_registry=True)
    cache = configure_api_cache(_redis_params(), namespace=TEST_NAMESPACE)
    bound = {}

    @ep.cache(ttl=0.05)
    async def loop_bound(n: int):
        loop = asyncio.get_running_loop()
        if bound.setdefault("loop", loop) is not loop:
            raise RuntimeError("attached to a different loop")
        return n

    try:
        for n in (1, 2):
            cache.recompute(loop_bound._api_cache_spec, lambda n: n, (n,), {})
            rconn.hincrby(cache.cache_key_for(loop_bound, n), "hits", 1)
        time.sleep(0.1)
        assert tick() == {
            "checked": 2,
            "rebuilt": 2,
            "deleted": 0,
            "skipped": 0,
            "errors": 0,
        }
        for n in (1, 2):
            rconn.hincrby(cache.cache_key_for(loop_bound, n), "hits", 1)
        time.sleep(0.1)
        assert tick()["rebuilt"] == 2  # next Celery run: still the same loop
    finally:
        asyncio.run(cache.close())
        assert bound["loop"].is_closed()
        reset_api_cache(clear_registry=True)
        keys = rconn.keys(f"{TEST_NAMESPACE}:*")
        if keys:
            rconn.delete(*keys)
        rconn.close()


def test_repeated_asyncio_run_atick_does_not_leak_connections():
    import gc

    admin = SyncRedis(**_redis_params(), decode_responses=True)
    reset_api_cache(clear_registry=True)
    cache = configure_api_cache(_redis_params(), namespace=TEST_NAMESPACE)

    @ep.cache(ttl=0.01)
    async def report(n: int):
        return n

    async def seed():
        await report(1)
        await report(1)

    gc.disable()
    try:
        asyncio.run(seed())
        before = len(admin.client_list())
        for _ in range(15):
            asyncio.run(atick())
        assert len(admin.client_list()) <= before
    finally:
        gc.enable()
        asyncio.run(cache.close())
        reset_api_cache(clear_registry=True)
        keys = admin.keys(f"{TEST_NAMESPACE}:*")
        if keys:
            admin.delete(*keys)
        admin.close()


def test_duplicate_cache_ids_are_rejected():
    reset_api_cache(clear_registry=True)

    @ep.cache(ttl=60, key_prefix="books")
    def list_books():
        return ["a"]

    with pytest.raises(ValueError, match="'books' is already used by"):

        @ep.cache(ttl=60, key_prefix="books")
        def count_books():
            return 1

    # Re-decorating the same function (e.g. a module reload) is fine
    ep.cache(ttl=60, key_prefix="books")(list_books.__wrapped__)
    reset_api_cache(clear_registry=True)


@pytest.mark.asyncio
async def test_none_results_delete_entries_for_not_found_endpoints(api_cache):
    cache, _ = api_cache
    books = {5: "Dune"}

    @ep.cache(ttl=0.1)
    async def get_book(book_id: int):
        return books.get(book_id)

    @ep.cache(ttl=0.1)
    def get_book_sync(book_id: int):
        return books.get(book_id)

    for fn in (get_book, get_book_sync):
        cache.register_compute_fn(
            fn._api_cache_spec, fn.__wrapped__, delete_on_none=True
        )

    assert await get_book(5) == "Dune"
    assert await get_book(5) == "Dune"  # hit
    assert get_book_sync(5) == "Dune"
    assert get_book_sync(5) == "Dune"  # hit

    del books[5]
    await asyncio.sleep(0.15)
    res = await atick()
    assert res["deleted"] == 2
    assert res["rebuilt"] == 0
    assert await get_book.stats(5) is None
    assert get_book_sync.stats(5) is None

    # recompute() of a vanished resource also deletes instead of caching null
    books[6] = "Emma"
    await get_book(6)
    get_book_sync(6)
    del books[6]
    assert await get_book.recompute(6) is None
    assert await get_book.stats(6) is None
    assert get_book_sync.recompute(6) is None
    assert get_book_sync.stats(6) is None


@pytest.mark.asyncio
async def test_tick_deletes_entries_whose_params_no_longer_bind(api_cache):
    cache, rconn = api_cache

    @ep.cache(ttl=0.1)
    async def list_books(page_no: int):
        return [page_no]

    @ep.cache(ttl=0.1)
    def list_books_sync(page_no: int):
        return [page_no]

    await list_books(1)
    await list_books(1)  # hit
    list_books_sync(1)
    list_books_sync(1)  # hit
    # Simulate entries written before the parameter was renamed from "page"
    for key in (
        cache.cache_key_for(list_books, 1),
        cache.cache_key_for(list_books_sync, 1),
    ):
        await rconn.hset(key, "params", '{"page":1}')

    await asyncio.sleep(0.15)
    res = await atick(funcs=[list_books])
    assert res == {"checked": 1, "rebuilt": 0, "deleted": 1, "skipped": 0, "errors": 0}
    assert await list_books.stats(1) is None

    res = await asyncio.to_thread(tick, funcs=[list_books_sync])
    assert res == {"checked": 1, "rebuilt": 0, "deleted": 1, "skipped": 0, "errors": 0}
    assert list_books_sync.stats(1) is None
