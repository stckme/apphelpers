=====
Usage
=====

To use Common helper libraries for Python Apps in a project::

    import apphelpers

Securing APIs
=============


Example
--------

.. code-block:: python

   from apphelpers.rest import endpoint as ep

   @ep.login_required
   def foo_api():
      return "bar"

Supported directives
--------------------

login_required
~~~~~~~~~~~~~~
Boolean: True / False

If this is set to True only authenticated users are allowed to access the API.
By default APIs are public.

any_group_required
~~~~~~~~~~~~~~~
List/Tuple

User accessing the API must be member of any of the groups specified

all_groups_required
~~~~~~~~~~~~~~~
List/Tuple

User accessing the API must be member of all the groups specified

.. code-block:: python

   from apphelpers.rest import endpoint as ep

   @ep.all_groups_required('admin', 'moderator')
   def foo_api():
      return "bar"



groups_forbidden
~~~~~~~~~~~~~~~~

List/Tuple

API Access is forbidden to the members of specified groups.


API Caching (FastAPI)
=====================

``@ep.cache`` caches JSON-serializable FastAPI endpoint responses in Redis using a
**Stale-While-Revalidate (SWR)** strategy where stored entries **never expire** in
Redis.

Key guarantees:

* **Never-expiring Redis storage**: Cached payloads are stored as JSON with a
  ``computed_at`` timestamp and no Redis TTL, so responses remain available even if a
  background refresh fails.
* **Stale-While-Revalidate (SWR)**: When ``ttl`` (seconds) is specified and elapsed,
  requests immediately receive the cached value while a single lock-guarded
  background task recomputes and updates Redis.
* **Cold-miss single-flight**: If a cached value is not yet available, concurrent
  callers wait for the single in-flight computation (coordinated across workers via a
  Redis lock) rather than stampeding the backend.
* **Per-parameter cache copies**: Distinct argument combinations map to distinct
  canonical Redis keys (positional, keyword, and default arguments are normalized).
* **Direct Python calls & ``recompute()``**: Calling a decorated function directly in
  Python uses the cache; calling ``func.recompute(*args, **kwargs)`` forces immediate
  recomputation and overwrites the cached entry regardless of ``ttl``.
* **Auth & DB transaction ordering**: In ``APIFactory``, authentication and
  authorization still run before serving cached responses, and cache hits skip opening
  a database transaction.
* **Debug visibility**: When ``debug=True`` (defaults to ``settings.DEBUG``), cache
  hits are both logged (``app_logger.debug``) and printed to stdout.

Basic Usage
-----------

Decorate sync or async FastAPI endpoints with ``@ep.cache``:

.. code-block:: python

   from apphelpers.rest import endpoint as ep

   # Stored permanently in Redis; refreshed only via foo.recompute(...)
   @ep.skip_authorization
   @ep.cache(ttl=None)
   def foo(a: int, b: int):
       return a + b

   # Stale-While-Revalidate: refreshed in the background after 60 seconds
   @ep.skip_authorization
   @ep.cache(ttl=60)
   async def get_site_stats(site_id: int):
       return {"site_id": site_id, "posts": 42}

   # Force immediate recomputation for specific parameters (overrides ttl)
   foo.recompute(1, 2)
   await get_site_stats.recompute(site_id=1)

``@ep.cache`` can be stacked in any order with other endpoint decorators such as
``@ep.login_required``, ``@ep.any_group_required(...)``, ``@ep.not_found_on_none``,
and ``@ep.response_model(...)``.

Wiring with ``APIFactory``
--------------------------

Call ``api_factory.setup_cache(...)`` (or pass ``cache_conn`` to ``APIFactory``)
before registering routes:

.. code-block:: python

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

Startup Pre-computation & Periodic Refresh (Best Practice)
----------------------------------------------------------

Pre-computation is intentionally **explicit** so you control exactly which endpoints
and parameter combinations are warmed at startup, after DB/Redis pools are ready.

The recommended pattern is to call ``await api_factory.precompute(...)`` inside your
FastAPI ``lifespan`` context manager, wrapped with ``api_factory.cache_lifespan()``
to manage the periodic refresher and graceful shutdown:

.. code-block:: python

   from contextlib import asynccontextmanager
   import fastapi

   @asynccontextmanager
   async def lifespan(app: fastapi.FastAPI):
       # Warm critical endpoints on startup (skips if already fresh in Redis;
       # safe across multi-worker deployments via distributed Redis locks).
       await api_factory.precompute(foo, 1, 2)

       # Pre-compute AND keep refreshed independently every `ttl` seconds
       await api_factory.precompute(get_site_stats, site_id=1, periodic=True)

       # Starts the periodic refresh loop and cleans up tasks/connections on exit
       async with api_factory.cache_lifespan():
           yield

   app = fastapi.FastAPI(lifespan=lifespan)
   for router in api_factory.list_routers():
       app.include_router(router)

Pass ``force=True`` to ``precompute(...)`` if you want startup to overwrite an
already-cached entry unconditionally, or use ``api_factory.schedule_refresh(...)`` to
register periodic refresh without blocking startup.

Independent Recomputation (Celery / Cron / Scripts)
---------------------------------------------------

Outside the FastAPI process (for example, in a Celery worker or cron script), call
``configure_api_cache`` once and invoke ``recompute(...)`` directly:

.. code-block:: python

   from apphelpers.rest.cache import configure_api_cache
   from myapp.endpoints import foo

   configure_api_cache(cache_conn)
   foo.recompute(1, 2)

Notes on Serialization
----------------------

Cached responses must be JSON-serializable (primitives, ``dict``, ``list``, ``None``,
and types supported by FastAPI's ``jsonable_encoder`` such as Pydantic models,
``datetime``, ``UUID``, and ``Enum``). Because stored entries never expire, JSON keeps
cached payloads safe across deployments and easy to inspect in Redis.
