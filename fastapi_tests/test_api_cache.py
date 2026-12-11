import asyncio
import logging
from typing import Optional

import fastapi
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
import pytest
import pytest_asyncio
from redis.asyncio import Redis as AsyncRedis

import settings
from apphelpers.async_sessions import SessionDBHandler
from apphelpers.rest import endpoint as ep
from apphelpers.rest.cache import (
    atick,
    configure_api_cache,
    get_api_cache,
    reset_api_cache,
)
from apphelpers.rest.fastapi import APIFactory, AuthParams
from fastapi_tests.app.models import Book, db

TEST_CACHE_NS = "test_fastapi_apicache"


def _redis_conn():
    return dict(
        host=settings.SESSIONSDB_HOST,
        port=settings.SESSIONSDB_PORT,
        password=settings.SESSIONSDB_PASSWD,
        db=settings.SESSIONSDB_NO,
    )


async def _clear_cache_keys(rconn: AsyncRedis):
    keys = await rconn.keys(f"{TEST_CACHE_NS}:*")
    if keys:
        await rconn.delete(*keys)


class ItemSchema(BaseModel):
    name: str
    count: int
    note: Optional[str] = None


@pytest_asyncio.fixture
async def cached_app_bundle():
    rconn = AsyncRedis(**_redis_conn(), decode_responses=True)
    await rconn.ping()
    await _clear_cache_keys(rconn)
    reset_api_cache(clear_registry=True)

    state = {
        "sync_mult": 1,
        "sync_calls": 0,
        "tick_val": "initial",
        "tick_calls": 0,
        "secure_calls": 0,
        "not_found_calls": 0,
        "book_calls": 0,
        "titles": {5: "Dune"},
    }

    @ep.skip_authorization
    @ep.cache(ttl=None, idle_ttl=3600)
    def sync_sum(a: int, b: int):
        state["sync_calls"] += 1
        return (a + b) * state["sync_mult"]

    @ep.skip_authorization
    @ep.cache(ttl=0.1)
    async def tick_endpoint():
        state["tick_calls"] += 1
        return {"value": state["tick_val"], "calls": state["tick_calls"]}

    # Test decorator stacking: @ep.login_required ABOVE @ep.cache
    @ep.login_required
    @ep.any_group_required("vip")
    @ep.cache(ttl=None)
    async def secure_above():
        state["secure_calls"] += 1
        return {"secret": "above", "calls": state["secure_calls"]}

    # Test decorator stacking: @ep.cache ABOVE @ep.login_required
    @ep.cache(ttl=None)
    @ep.login_required
    @ep.any_group_required("vip")
    async def secure_below():
        state["secure_calls"] += 1
        return {"secret": "below", "calls": state["secure_calls"]}

    # Test @ep.not_found_on_none + @ep.response_model with @ep.cache
    @ep.skip_authorization
    @ep.not_found_on_none
    @ep.response_model(ItemSchema)
    @ep.cache(ttl=None, idle_ttl=3600)
    async def get_item(name: str):
        state["not_found_calls"] += 1
        if name == "missing":
            return None
        return {"name": name, "count": state["not_found_calls"]}

    # not_found_on_none + tick: a vanished resource must go back to 404
    @ep.skip_authorization
    @ep.not_found_on_none
    @ep.cache(ttl=0.1)
    async def get_title(book_id: int):
        return state["titles"].get(book_id)

    # Returns a model instance with an unset optional field
    @ep.skip_authorization
    @ep.response_model(ItemSchema)
    @ep.cache(ttl=60)
    async def get_model_item(name: str):
        return ItemSchema(name=name, count=7)

    # Test DB transaction inside cache miss (skipped on cache hit)
    @ep.skip_authorization
    @ep.cache(ttl=0.1)
    async def cached_book_count():
        state["book_calls"] += 1
        return await db.count(Book.select())

    logger = logging.getLogger("test_fastapi_api_cache")
    logger.setLevel(logging.DEBUG)

    api_factory = APIFactory(sessiondb_conn=_redis_conn())
    api_factory.setup_db_transaction(db)
    api_factory.setup_cache(
        _redis_conn(),
        debug=True,
        logger=logger,
        namespace=TEST_CACHE_NS,
    )

    api_factory.get("/sync-sum")(sync_sum)
    api_factory.get("/tick-ep")(tick_endpoint)
    api_factory.get("/secure-above")(secure_above)
    api_factory.get("/secure-below")(secure_below)
    api_factory.get("/items/{name}")(get_item)
    api_factory.get("/model-items/{name}")(get_model_item)
    api_factory.get("/titles/{book_id}")(get_title)
    api_factory.get("/cached-books")(cached_book_count)

    app = fastapi.FastAPI()
    for router in api_factory.list_routers():
        app.include_router(router)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield {
            "app": app,
            "client": client,
            "factory": api_factory,
            "state": state,
            "rconn": rconn,
            "endpoints": {
                "sync_sum": sync_sum,
                "tick_endpoint": tick_endpoint,
                "secure_above": secure_above,
                "secure_below": secure_below,
                "get_item": get_item,
                "get_model_item": get_model_item,
                "get_title": get_title,
                "cached_book_count": cached_book_count,
            },
        }

    await api_factory.api_cache.close()
    reset_api_cache(clear_registry=True)
    await _clear_cache_keys(rconn)
    await rconn.aclose()


@pytest.mark.asyncio
async def test_fastapi_sync_endpoint_stats_recompute_and_delete(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]
    sync_sum = cached_app_bundle["endpoints"]["sync_sum"]

    r1 = await client.get("/sync-sum", params={"a": 2, "b": 3})
    assert r1.status_code == 200
    assert r1.json() == 5

    r2 = await client.get("/sync-sum", params={"a": 10, "b": 5})
    assert r2.status_code == 200
    assert r2.json() == 15
    assert state["sync_calls"] == 2
    assert sync_sum.stats(2, 3)["hits"] == 0

    # Cache hit via HTTP increments hits
    r3 = await client.get("/sync-sum", params={"a": 2, "b": 3})
    assert r3.json() == 5
    assert state["sync_calls"] == 2
    assert sync_sum.stats(2, 3)["hits"] == 1

    # Direct Python call hits the same Redis entry
    assert sync_sum(2, 3) == 5
    assert state["sync_calls"] == 2
    assert sync_sum.stats(2, 3)["hits"] == 2

    # delete() refuses to delete active entry (2, 3), deletes unused (10, 5)
    assert sync_sum.delete(2, 3) is False
    assert sync_sum.delete(10, 5) is True
    assert sync_sum.stats(10, 5) is None

    # recompute() updates (2, 3) and clears its stats
    state["sync_mult"] = 10
    assert sync_sum.recompute(2, 3) == 50
    assert sync_sum.stats(2, 3)["hits"] == 0

    r4 = await client.get("/sync-sum", params={"a": 2, "b": 3})
    assert r4.json() == 50
    assert sync_sum.stats(2, 3)["hits"] == 1


@pytest.mark.asyncio
async def test_fastapi_tick_rebuilds_active_and_clears_unused(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]
    tick_endpoint = cached_app_bundle["endpoints"]["tick_endpoint"]

    # First request builds cache (hits == 0)
    r1 = await client.get("/tick-ep")
    assert r1.status_code == 200
    assert r1.json() == {"value": "initial", "calls": 1}

    # Record a cache hit so entry is active
    r2 = await client.get("/tick-ep")
    assert r2.json() == {"value": "initial", "calls": 1}
    assert (await tick_endpoint.stats())["hits"] == 1

    await asyncio.sleep(0.15)
    state["tick_val"] = "updated"

    # Request before tick serves cached value without hitting handler
    r3 = await client.get("/tick-ep")
    assert r3.json() == {"value": "initial", "calls": 1}
    assert state["tick_calls"] == 1

    # Tick rebuilds active entry and clears stats
    summary = await atick()
    assert summary["rebuilt"] == 1
    assert (await tick_endpoint.stats())["hits"] == 0

    r4 = await client.get("/tick-ep")
    assert r4.json() == {"value": "updated", "calls": 2}

    # Rebuild again to reset hits == 0, let TTL elapse with zero hits -> auto-delete
    await tick_endpoint.recompute()
    await asyncio.sleep(0.15)
    summary2 = await atick()
    assert summary2["deleted"] == 1
    assert await tick_endpoint.stats() is None


@pytest.mark.asyncio
async def test_fastapi_auth_runs_before_cache(
    cached_app_bundle, sessionsdb: SessionDBHandler
):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]

    vip_sid = await sessionsdb.create(uid=5001, groups=["vip"])
    basic_sid = await sessionsdb.create(uid=5002, groups=["basic"])

    try:
        for path, expected in (("/secure-above", "above"), ("/secure-below", "below")):
            ok = await client.get(path, headers={"Authorization": vip_sid})
            assert ok.status_code == 200
            assert ok.json()["secret"] == expected

            # Unauthenticated / unauthorized requests are still blocked when warm
            assert (await client.get(path)).status_code == 401
            assert (
                await client.get(path, headers={"Authorization": basic_sid})
            ).status_code == 403

            before_calls = state["secure_calls"]
            ok2 = await client.get(path, headers={"Authorization": vip_sid})
            assert ok2.status_code == 200
            assert ok2.json() == ok.json()
            assert state["secure_calls"] == before_calls
    finally:
        await sessionsdb.destroy(vip_sid)
        await sessionsdb.destroy(basic_sid)


@pytest.mark.asyncio
async def test_fastapi_not_found_and_response_model(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]

    # Missing item returns 404 and is NOT cached
    assert (await client.get("/items/missing")).status_code == 404
    assert (await client.get("/items/missing")).status_code == 404
    assert state["not_found_calls"] == 2

    # Present item is cached and respects response_model_exclude_unset
    r_ok = await client.get("/items/widget")
    assert r_ok.status_code == 200
    assert r_ok.json() == {"name": "widget", "count": 3}

    r_ok2 = await client.get("/items/widget")
    assert r_ok2.status_code == 200
    assert r_ok2.json() == {"name": "widget", "count": 3}
    assert state["not_found_calls"] == 3


@pytest.mark.asyncio
async def test_fastapi_db_cached_endpoint_recompute_and_tick(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]
    cached_book_count = cached_app_bundle["endpoints"]["cached_book_count"]

    await db.aexecute(Book.delete())
    try:
        await Book.acreate(name="Clean Code")

        r1 = await client.get("/cached-books")
        assert r1.status_code == 200
        assert r1.json() == 1
        assert state["book_calls"] == 1

        # Insert another book; cached endpoint still returns 1 and increments hits
        await Book.acreate(name="Refactoring")
        r2 = await client.get("/cached-books")
        assert r2.json() == 1
        assert state["book_calls"] == 1
        assert (await cached_book_count.stats())["hits"] == 1

        # Tick rebuilds inside a DB transaction once TTL passes
        await asyncio.sleep(0.15)
        res = await atick(funcs=[cached_book_count])
        assert res["rebuilt"] == 1
        assert (await cached_book_count.stats())["hits"] == 0
        assert (await client.get("/cached-books")).json() == 2

        # Explicit recompute refreshes immediately too
        await Book.acreate(name="Design Patterns")
        assert await cached_book_count.recompute() == 3
        assert (await client.get("/cached-books")).json() == 3
    finally:
        await db.aexecute(Book.delete())


def test_registering_cached_endpoint_without_setup_cache_raises():
    reset_api_cache(clear_registry=True)
    factory = APIFactory()

    @ep.skip_authorization
    @ep.cache(ttl=60)
    async def unconfigured():
        return "oops"

    with pytest.raises(RuntimeError, match="setup_cache"):
        factory.get("/unconfigured")(unconfigured)


@pytest.mark.asyncio
async def test_fastapi_cached_response_model_keeps_exclude_unset(cached_app_bundle):
    client = cached_app_bundle["client"]
    get_model_item = cached_app_bundle["endpoints"]["get_model_item"]

    expected = {"name": "gizmo", "count": 7}  # "note" was never set
    cold = await client.get("/model-items/gizmo")
    assert cold.status_code == 200
    assert cold.json() == expected
    hit = await client.get("/model-items/gizmo")
    assert hit.json() == expected
    assert (await get_model_item.stats("gizmo"))["hits"] == 1

    # tick() rebuilds through the same encoder
    await get_model_item.delete("gizmo", force=True)
    await client.get("/model-items/gizmo")
    rconn = cached_app_bundle["rconn"]
    key = get_api_cache().cache_key_for(get_model_item, "gizmo")
    assert "note" not in await rconn.hget(key, "data")


def test_cached_endpoint_rejects_user_param():
    with pytest.raises(TypeError, match="parameter 'user' has type User"):

        @ep.cache(ttl=60)
        async def leaky(user: AuthParams.user):
            return user.id

    @ep.cache(ttl=60)
    async def per_user(user_id: AuthParams.user_id):
        return user_id


@pytest.mark.asyncio
async def test_factory_without_setup_cache_uses_configured_global_cache():
    reset_api_cache(clear_registry=True)
    cache = configure_api_cache(_redis_conn(), namespace=TEST_CACHE_NS)
    try:
        factory = APIFactory()

        @ep.skip_authorization
        @ep.cache(ttl=60)
        async def worker_side(n: int):
            return n * 2

        # e.g. a Celery worker importing endpoint modules
        factory.get("/worker-side")(worker_side)
        assert factory.api_cache is None
        assert await worker_side.recompute(4) == 8
    finally:
        await cache.close()
        reset_api_cache(clear_registry=True)
        rconn = AsyncRedis(**_redis_conn(), decode_responses=True)
        await _clear_cache_keys(rconn)
        await rconn.aclose()


@pytest.mark.asyncio
async def test_fastapi_not_found_after_tick_when_resource_vanishes(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]
    get_title = cached_app_bundle["endpoints"]["get_title"]

    assert (await client.get("/titles/5")).json() == "Dune"
    assert (await client.get("/titles/5")).json() == "Dune"  # hit
    assert (await client.get("/titles/6")).status_code == 404

    del state["titles"][5]
    await asyncio.sleep(0.15)
    res = await atick(funcs=[get_title])
    assert res["deleted"] == 1
    assert res["rebuilt"] == 0
    assert (await client.get("/titles/5")).status_code == 404
