import asyncio
from contextlib import asynccontextmanager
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
from apphelpers.rest.cache import reset_api_cache
from apphelpers.rest.fastapi import APIFactory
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

    state = {
        "sync_mult": 1,
        "sync_calls": 0,
        "swr_val": "initial",
        "swr_calls": 0,
        "secure_calls": 0,
        "not_found_calls": 0,
        "book_calls": 0,
        "periodic_val": 0,
    }

    @ep.skip_authorization
    @ep.cache(ttl=None)
    def sync_sum(a: int, b: int):
        state["sync_calls"] += 1
        return (a + b) * state["sync_mult"]

    @ep.skip_authorization
    @ep.cache(ttl=0.1)
    async def swr_endpoint():
        state["swr_calls"] += 1
        return {"value": state["swr_val"], "calls": state["swr_calls"]}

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
    @ep.cache(ttl=None)
    async def get_item(name: str):
        state["not_found_calls"] += 1
        if name == "missing":
            return None
        return {"name": name, "count": state["not_found_calls"]}

    # Test Piccolo DB transaction inside cache miss (skipped on cache hit)
    @ep.skip_authorization
    @ep.cache(ttl=None)
    async def cached_book_count():
        state["book_calls"] += 1
        return await Book.count()

    # Test startup precompute + periodic refresher
    @ep.skip_authorization
    @ep.cache(ttl=0.12)
    async def periodic_metric():
        state["periodic_val"] += 1
        return {"tick": state["periodic_val"]}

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
    api_factory.get("/swr")(swr_endpoint)
    api_factory.get("/secure-above")(secure_above)
    api_factory.get("/secure-below")(secure_below)
    api_factory.get("/items/{name}")(get_item)
    api_factory.get("/cached-books")(cached_book_count)
    api_factory.get("/periodic")(periodic_metric)

    @asynccontextmanager
    async def lifespan(app: fastapi.FastAPI):
        await api_factory.precompute(periodic_metric, periodic=True)
        async with api_factory.cache_lifespan():
            yield

    app = fastapi.FastAPI(lifespan=lifespan)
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
                "swr_endpoint": swr_endpoint,
                "secure_above": secure_above,
                "secure_below": secure_below,
                "get_item": get_item,
                "cached_book_count": cached_book_count,
                "periodic_metric": periodic_metric,
            },
        }

    await api_factory.api_cache.close()
    reset_api_cache()
    await _clear_cache_keys(rconn)
    await rconn.aclose()


@pytest.mark.asyncio
async def test_fastapi_sync_endpoint_caching_and_recompute(cached_app_bundle):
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

    # Cache hit via HTTP
    r3 = await client.get("/sync-sum", params={"a": 2, "b": 3})
    assert r3.json() == 5
    assert state["sync_calls"] == 2

    # Direct Python call also hits the same Redis cache entry
    assert sync_sum(2, 3) == 5
    assert state["sync_calls"] == 2

    # recompute() updates only (2, 3); (10, 5) keeps its cached copy
    state["sync_mult"] = 10
    assert sync_sum.recompute(2, 3) == 50
    assert state["sync_calls"] == 3

    r4 = await client.get("/sync-sum", params={"a": 2, "b": 3})
    assert r4.json() == 50
    r5 = await client.get("/sync-sum", params={"a": 10, "b": 5})
    assert r5.json() == 15
    assert state["sync_calls"] == 3


@pytest.mark.asyncio
async def test_fastapi_swr_over_http(cached_app_bundle):
    client = cached_app_bundle["client"]
    factory = cached_app_bundle["factory"]
    state = cached_app_bundle["state"]

    r1 = await client.get("/swr")
    assert r1.status_code == 200
    assert r1.json() == {"value": "initial", "calls": 1}

    await asyncio.sleep(0.15)
    state["swr_val"] = "updated"

    # Stale hit immediately serves old response and refreshes in background
    r2 = await client.get("/swr")
    assert r2.status_code == 200
    assert r2.json() == {"value": "initial", "calls": 1}

    await factory.api_cache.wait_for_background_tasks()

    r3 = await client.get("/swr")
    assert r3.status_code == 200
    assert r3.json() == {"value": "updated", "calls": 2}


@pytest.mark.asyncio
async def test_fastapi_auth_runs_before_cache(
    cached_app_bundle, sessionsdb: SessionDBHandler
):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]

    vip_sid = await sessionsdb.create(uid=5001, groups=["vip"])
    basic_sid = await sessionsdb.create(uid=5002, groups=["basic"])

    for path, expected in (("/secure-above", "above"), ("/secure-below", "below")):
        # Populate cache with authorized VIP user
        ok = await client.get(path, headers={"Authorization": vip_sid})
        assert ok.status_code == 200
        assert ok.json()["secret"] == expected

        # Cache is now warm — unauthenticated and non-VIP users MUST still be blocked!
        unauth = await client.get(path)
        assert unauth.status_code == 401

        forbidden = await client.get(path, headers={"Authorization": basic_sid})
        assert forbidden.status_code == 403

        # Authorized user gets cached response without recomputing
        before_calls = state["secure_calls"]
        ok2 = await client.get(path, headers={"Authorization": vip_sid})
        assert ok2.status_code == 200
        assert ok2.json() == ok.json()
        assert state["secure_calls"] == before_calls


@pytest.mark.asyncio
async def test_fastapi_not_found_and_response_model(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]

    # Missing item returns 404 and is NOT cached
    r_miss = await client.get("/items/missing")
    assert r_miss.status_code == 404
    r_miss2 = await client.get("/items/missing")
    assert r_miss2.status_code == 404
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
async def test_fastapi_db_cached_endpoint_and_recompute(cached_app_bundle):
    client = cached_app_bundle["client"]
    state = cached_app_bundle["state"]
    cached_book_count = cached_app_bundle["endpoints"]["cached_book_count"]

    await Book.delete(force=True).run()
    await Book.insert(Book(name="Clean Code")).run()

    r1 = await client.get("/cached-books")
    assert r1.status_code == 200
    assert r1.json() == 1
    assert state["book_calls"] == 1

    # Insert another book; cached endpoint still returns 1 without hitting DB
    await Book.insert(Book(name="Refactoring")).run()
    r2 = await client.get("/cached-books")
    assert r2.json() == 1
    assert state["book_calls"] == 1

    # Recompute refreshes cached count
    assert await cached_book_count.recompute() == 2
    r3 = await client.get("/cached-books")
    assert r3.json() == 2
    assert state["book_calls"] == 2


@pytest.mark.asyncio
async def test_fastapi_lifespan_precompute_and_periodic_refresh(cached_app_bundle):
    app = cached_app_bundle["app"]
    client = cached_app_bundle["client"]
    factory = cached_app_bundle["factory"]
    state = cached_app_bundle["state"]

    async with app.router.lifespan_context(app):
        # Precomputed on startup before any HTTP call
        assert state["periodic_val"] == 1

        r1 = await client.get("/periodic")
        assert r1.status_code == 200
        assert r1.json() == {"tick": 1}

        # Periodic refresher updates in background independently
        await asyncio.sleep(0.32)
        await factory.api_cache.wait_for_background_tasks()

        r2 = await client.get("/periodic")
        assert r2.status_code == 200
        assert r2.json()["tick"] > 1


def test_registering_cached_endpoint_without_setup_cache_raises():
    factory = APIFactory()

    @ep.skip_authorization
    @ep.cache(ttl=60)
    async def unconfigured():
        return "oops"

    with pytest.raises(RuntimeError, match="setup_cache"):
        factory.get("/unconfigured")(unconfigured)
