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

## Basic Usage

Decorate sync or async FastAPI endpoints with `@ep.cache`:

```python
from apphelpers.rest import endpoint as ep

# Stored permanently in Redis; refreshed only via foo.recompute(...)
@ep.skip_authorization
@ep.cache(ttl=None)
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

For `ttl=None` endpoints that should still auto-clear when idle, pass
`@ep.cache(ttl=None, idle_ttl=3600)` so `tick()` deletes zero-hit entries older
than `idle_ttl` without ever auto-rebuilding them.

## Wiring with `APIFactory`

Call `api_factory.setup_cache(...)` (or pass `cache_conn` to `APIFactory`)
before registering routes:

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

`tick()` runs both sync `def` and `async def` cached functions (an async
`atick()` is also available). It returns a summary dictionary:

```python
{"checked": 10, "rebuilt": 3, "deleted": 1, "skipped": 0, "errors": 0}
```

## Notes on Serialization & Parameters

- **Return values** must be JSON-serializable (primitives, `dict`, `list`, `None`,
  and types supported by FastAPI's `jsonable_encoder` such as Pydantic models,
  `datetime`, `UUID`, and `Enum`).
- **Function parameters** for endpoints rebuilt by `tick()` should be
  JSON-round-trippable primitives (`int`, `str`, `float`, `bool`, `None`, `list`,
  `dict`) so Celery can reconstruct the call arguments from Redis.
