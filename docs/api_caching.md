# API Caching (FastAPI)

`@ep.cache` caches JSON-serializable FastAPI endpoint responses in Redis. Stored
entries **never expire** in Redis; instead, a periodic `tick()` task (run via
Celery Beat) rebuilds stale entries that are actively being hit and auto-deletes
stale entries that have zero hits.

## Key Guarantees

- **Lazy build on first request**: No startup pre-computation is required. On a cold
  miss, concurrent callers wait on a distributed Redis single-flight lock until the
  response is available.
- **Never-expiring Redis Hash storage**: Each entry is stored as a Redis Hash
  (`data`, `computed_at`, `hits`, `params`) with no Redis TTL, keeping cached
  responses available even if a background rebuild fails.
- **Hit statistics (`foo.stats()`)**: Every cache hit atomically increments the
  Redis `hits` counter. Rebuilding (via `recompute()` or `tick()`) clears the
  stats (`hits = 0`).
- **Safe deletion (`foo.delete()`)**: Deletes a cached entry **only if it has zero
  hits** (and does not rebuild). Pass `force=True` to override the zero-hit guard.
- **Per-parameter cache copies**: Distinct argument combinations map to distinct
  canonical Redis keys (positional, keyword, and default arguments are normalized).
- **Celery `tick()` maintenance**: Checks every registered `@ep.cache` function and
  for entries past `ttl`:
  - `hits > 0`: rebuilds under a distributed lock and resets `hits` to `0`.
  - `hits == 0`: atomically deletes the unused entry without rebuilding.
- **Auth & DB transaction ordering**: In `APIFactory`, authentication and
  authorization always run before serving cached responses, and cache hits skip
  opening a database transaction.
- **Debug visibility**: When `debug=True` (defaults to `settings.DEBUG`), cache
  hits are both logged (`app_logger.debug`) and printed to stdout.
- **Bounded Redis usage**: Each function caches at most `max_entries` parameter
  combinations (default 1000). Calls with new combinations beyond that, or with
  parameters larger than 1 KB, are served uncached instead of growing Redis.
- **Redis failures don't break endpoints**: If the cache Redis errors, requests are
  served uncached (and Redis is skipped for 5 seconds) instead of returning 500.

## Basic Usage

Decorate sync or async FastAPI endpoints with `@ep.cache`:

```python
from apphelpers.rest import endpoint as ep
from apphelpers.rest.fastapi import AuthParams

# Never rebuilt automatically (refresh via foo.recompute(...)); copies with no
# hits for an hour are deleted by tick(). idle_ttl is required here because
# foo has parameters.
@ep.skip_authorization
@ep.cache(ttl=None, idle_ttl=3600)
def foo(a: int, b: int):
    return a + b

# Rebuilt by Celery tick() after 60s when active (hits > 0), or auto-deleted if unused
@ep.skip_authorization
@ep.cache(ttl=60)
async def get_site_stats(site_id: int):
    return {"site_id": site_id, "posts": 42}

# Zero-argument endpoint
@ep.skip_authorization
@ep.cache(ttl=300)
def get_summary():
    return {"total": 100}

# Per-user data: the user id must be a parameter, so it is part of the cache key
@ep.cache(ttl=60, max_entries=10_000)
async def get_my_stats(user_id: AuthParams.user_id):
    return {"user_id": user_id}
```

### Controlling the Cache

```python
# Force immediate recomputation (overrides ttl and clears hit stats)
foo.recompute(1, 2)
await get_site_stats.recompute(site_id=1)

# Inspect hit statistics
foo.stats(1, 2)       # {"key": ..., "hits": 5, "computed_at": ..., "age": ..., "params": {"a": 1, "b": 2}}
foo.stats()           # {"total_hits": ..., "count": ..., "entries": [...]}
get_summary.stats()   # {"key": ..., "hits": 3, "computed_at": ..., "age": ..., "params": {}} or None

# Delete only when hits == 0 (does not rebuild)
foo.delete(1, 2)      # False if hits > 0, True if deleted
foo.delete()          # Deletes all zero-hit copies of foo, returns count deleted
get_summary.delete()  # False if hits > 0, True if deleted
foo.delete(1, 2, force=True)  # Override zero-hit guard
```

`@ep.cache` can be stacked in any order with other endpoint decorators such as
`@ep.login_required`, `@ep.any_group_required(...)`, `@ep.not_found_on_none`,
and `@ep.response_model(...)`.

`ttl=None` endpoints are never rebuilt by `tick()`. If the function has
parameters, `idle_ttl` is required: `tick()` deletes zero-hit entries older than
`idle_ttl`, so entries created by junk parameters can't fill the cache forever.
Zero-argument functions have a single entry and may use `ttl=None` alone.

## Parameters & Limits

Parameter types are checked when the decorator runs (i.e. at import time); an
unsupported parameter raises `TypeError` with the parameter name.

- **Allowed**: `int`, `float`, `str`, `bool`, `None`, `Enum` subclasses,
  `Literal[...]` of these, and `list[...]`, `dict[str, ...]`, `Optional[...]` /
  unions built from them. `Annotated[...]` is unwrapped, so dependencies that
  return allowed types work (e.g. `AuthParams.user_id`, `RequestHeaders.user_agent`).
- **Rejected**: `User` (`AuthParams.user`, which contains the session id),
  `Request`, `BackgroundTasks`, `bytes`/files, bare `list`/`dict`, dicts with
  non-`str` keys, Pydantic models, other objects, unannotated parameters and
  `*args`/`**kwargs`.

When `tick()` rebuilds an entry, the stored JSON parameters are converted back to
the annotated types (e.g. `"red"` back to `Color.RED`) before calling the function.

Limits (each logs a warning at most once a minute per function):

| Limit | Default | When exceeded |
| ----- | ------- | ------------- |
| `max_entries` per function | 1000 (`@ep.cache(max_entries=...)`, `None` = unlimited) | new combinations are computed but not stored; existing entries keep being served |
| Canonical parameters JSON size | 1 KB (`apphelpers.rest.cache.MAX_PARAMS_BYTES`) | the call is computed but not stored |

The count comes from the function's index set, which `tick()` and `stats()` prune
when entries vanish from Redis. The cap protects Redis memory, not your database:
uncached calls still run the handler, so rate limiting still belongs at the
gateway. For defense in depth, run the cache on its own Redis instance with
`maxmemory` and an `allkeys-lru` policy.

## Redis Failures

On the request path, a Redis error (connection refused, timeout, …) never fails
the request. The handler is called directly, its result is returned uncached, a
warning is logged, and Redis is skipped for the next 5 seconds
(`REDIS_RETRY_INTERVAL`) so requests don't each wait for redis-py's retries.
`recompute()`, `stats()`, `delete()` and `tick()` still raise Redis errors, so
maintenance failures stay visible.

## Wiring with `APIFactory`

Call `api_factory.setup_cache(...)` (or pass `cache_conn` to `APIFactory`)
before registering routes. A factory without its own cache uses the process-wide
one from `configure_api_cache(...)`, so a Celery worker can import endpoint
modules after calling `configure_api_cache` alone. There is one cache per process:
`setup_cache` and `configure_api_cache` both replace it.

```python
import fastapi
from apphelpers.rest.fastapi import APIFactory

cache_conn = dict(
    host="127.0.0.1",
    port=6379,
    password=None,
    db=1,
)

api_factory = APIFactory(sessiondb_conn=sessiondb_conn)
api_factory.setup_cache(cache_conn)  # debug defaults to settings.DEBUG
api_factory.setup_db_transaction(db)
setup_routes(api_factory)

app = fastapi.FastAPI()
for router in api_factory.list_routers():
    app.include_router(router)
```

## Periodic Refresh & Auto-Cleanup with Celery Beat

Register `apphelpers.rest.cache.tick` as a periodic Celery task (using
`apphelpers.utilities.celery.Celery`). Ensure the modules defining your
`@ep.cache` endpoints are imported in the Celery worker so they are registered:

```python
from apphelpers.db.peewee import dbtransaction
from apphelpers.rest.cache import configure_api_cache, tick
from apphelpers.utilities.celery import Celery
import myapp.endpoints  # noqa: F401 - registers @ep.cache functions

configure_api_cache(cache_conn, db_wrapper=dbtransaction(db))

celery_app = Celery("myapp", broker="redis://127.0.0.1:6379/0")
celery_app.add_periodic_task(schedule=60, task=tick)
```

`tick()` runs both sync `def` and `async def` cached functions. Async functions
run on one event loop per worker thread that is reused across ticks, so async DB
pools (e.g. async Peewee, which is bound to the loop it first ran on) keep working.
Prefer `tick()` for Celery. `atick()` is the async counterpart for code already
running in an event loop. If it has to create its own Redis client (e.g. in
`asyncio.run(atick())`), it closes that client before returning.

It returns a summary dictionary:

```python
{"checked": 10, "rebuilt": 3, "deleted": 1, "skipped": 0, "errors": 0}
```

Besides deleting zero-hit entries, `tick()` deletes (rather than rebuilds):

- entries whose stored parameters no longer fit the function, e.g. after a
  parameter was renamed in a deploy. The next request rebuilds them under the new
  signature.
- entries of `@ep.not_found_on_none` endpoints whose handler now returns `None`,
  so the endpoint answers 404 again instead of serving a cached `null`.
  `recompute()` does the same.

Each cached function needs a unique cache id: its `key_prefix`, or else its
`module.qualname`. Registering a second, different function under an id that is
already in use raises `ValueError`. Re-running the same `def` (e.g. on a module
reload) is allowed.

## Notes on Serialization & Parameters

- **Return values** must be JSON-serializable (primitives, `dict`, `list`, `None`,
  and types supported by FastAPI's `jsonable_encoder` such as Pydantic models,
  `datetime`, `UUID`, and `Enum`).
- **Response models**: with `@ep.response_model(...)`, cached data is encoded
  using the route's `response_model_exclude_unset` / `by_alias` /
  `exclude_defaults` / `exclude_none` settings, so cached and uncached responses
  match.
- **Function parameters**: see [Parameters & Limits](#parameters--limits).
