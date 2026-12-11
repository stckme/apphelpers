# AGENTS.md

`apphelpers` is a shared library imported by several production services.
Every exported name, decorator attribute, `User` field, error class and Redis key format
is a contract with code you cannot see. **When in doubt, add; don't change or remove.**

Read this file top to bottom before editing. Section 3 (footguns) is the part most
likely to save you from shipping a bug.

`CLAUDE.md` is a symlink to this file. Edit `AGENTS.md`, never replace the link.

---

## 1. Ground rules

1. **No new runtime dependencies.** `pyproject.toml` `dependencies` is deliberately just
   `loguru` + `google-auth`. Everything else (FastAPI, Hug, Peewee, asyncpg, greenlet,
   Piccolo, redis, Celery, honeybadger, converge, html2text, PyJWT, pytz, …) is optional
   and installed by the consumer. Import optional packages inside the module that needs
   them. Dev/test packages go in `requirements_dev.txt`.
2. **Python ≥ 3.10** (`requires-python` in `pyproject.toml`). The code uses
   `match`/`case` (`db/async_peewee.py`) and runtime-evaluated `X | None` annotations
   (`rest/fastapi.py`). CI uses 3.10. Don't add syntax newer
   than 3.10.
3. **Keep sync/async twins in lockstep.** A fix or feature in one goes into the other,
   with tests for both:
   - `sessions.py` ↔ `async_sessions.py`
   - `utilities/caching.py` ↔ `utilities/async_caching.py`
   - `db/peewee.py` ↔ `db/async_peewee.py`
   - inside `rest/cache.py`: each `APICache` sync method ↔ its `a`-prefixed twin
     (`get_or_compute`/`aget_or_compute`, `tick`/`atick`, …)

   The twins have already drifted (sync `SessionDBHandler.get(sid, keys=[])` vs async
   `keys=None`; sync `exists()` returns an int, async returns a bool;
   `uid2bound_sids` batches `SREM` only in the sync version). Don't add more drift. If
   you touch one of these spots, align it.
4. **Keep `converge.settings` out of library internals.** Only `loggers.py`,
   `rest/common.py`, `rest/fastapi.py`, `rest/hug.py` and `utilities/email.py` may
   import it. `sessions*`, `db/*`, `utilities/caching*`, `utilities/celery.py`,
   `socialauth/*` and **`rest/cache.py`** take configuration as arguments. (For example,
   `APIFactory.setup_cache` reads `settings.DEBUG` and passes it to the settings-free
   `configure_api_cache`.)
5. **Never weaken `utilities/email.py`'s recipient filter.** When `settings.DEBUG` is
   true or `settings.APP_MODE != "prod"`, mail goes only to `INTERNAL_EMAIL_DOMAINS`.
6. **FastAPI is the main framework. Hug is legacy:** fix bugs there, but add no
   features. `@ep.cache` is FastAPI-only.

## 2. How a FastAPI request flows (`apphelpers/rest/fastapi.py`)

### Consumer wiring (order matters)

```python
api_factory = APIFactory(
    sessiondb_conn=...,        # enables auth; omit → every route is public
    urls_prefix="/api",
    site_identifier="site_id", # enables multi-site ACL (route kwarg name)
    cache_conn=...,            # or api_factory.setup_cache(...); needed for @ep.cache
)
api_factory.setup_honeybadger_monitoring()   # reads settings.HONEYBADGER_API_KEY
api_factory.setup_db_transaction(db)         # Peewee db, AsyncPostgresqlDatabase, or Piccolo engine
setup_routes(api_factory)                    # @api_factory.get(...) etc.
app = fastapi.FastAPI(lifespan=...)
for router in api_factory.list_routers():    # auth routers first, unsecure last: keep it that way
    app.include_router(router)
```

`build()` reads `self.access_wrapper`, `self.honeybadger_wrapper`, `self.db_tr_wrapper`
and `self.api_cache` **when each route is registered**, so every `setup_*`/`enable_*`
call must come before `setup_routes`. A late call does nothing for routes already
registered, and nothing tells you so.

### Router choice (`choose_router`), then wrapper chain (`build`)

| Endpoint flags                                 | Router                                    |
| ---------------------------------------------- | ----------------------------------------- |
| `auth_by_cookie_or_header` (+ `login_optional`) | (optional_)auth_by_cookie_or_header_router |
| `login_optional`                                | optional_auth_by_header_router            |
| `skip_authorization`                            | unsecure_router                           |
| none, sessions configured                       | auth_by_header_router (sets `f.login_required = True`) |
| none, no sessions                               | unsecure_router                           |

Under Piccolo with `setup_db_transaction`, each router has a `*_with_dbtransaction`
twin that carries the transaction as a router `Depends`. Endpoints with
`@ep.skip_dbtransaction` or `@ep.cache` use the plain routers.

The auth `APIRoute` subclasses load the session from Redis into
`request.state.user` (a `User`). Optional-auth routers swallow `InvalidSessionError`.

Wrapper nesting, outermost first:

```
normal:  access_wrapper(honeybadger_wrapper(raise_not_found_on_none(db_tr_wrapper(f))))
cached:  access_wrapper(honeybadger_wrapper(cached_endpoint))
         where a cache miss runs raise_not_found_on_none(db_wrapper(raw_f))
```

- `access_wrapper` must stay outermost. It adds `_request: Request` to the signature so
  FastAPI injects it, and it does authentication (401), then group/authorizer checks
  (403), before any DB or cache work. It is only applied when `login_required` is set.
- **Multi-site** (`multisite_access_wrapper`): takes `int(kw[site_identifier])`, rejects
  site-bound sessions whose `user.site_ctx` differs (401) unless
  `@ep.ignore_site_ctx` is set, and unions `user.groups` with
  `user.site_groups[site_id]` before group checks.
- **Transactions:** sync Peewee → `dbtransaction(db)`. `AsyncPostgresqlDatabase` →
  `async_dbtransaction(db)`; a sync `def` handler runs via `await db.run(f, …)` in a
  greenlet. Piccolo → router dependency, or `_piccolo_tr_wrapper` for cached compute.
  Consumers using async Peewee must `await db.close_pool()` in lifespan teardown.
- `build()` sets defaults: `operation_id = f"{name}_{module}"`, `tags=[module]`,
  `response_model_exclude_unset=True` whenever a response model is set. Relative
  paths get `urls_prefix`; trailing `/` is stripped.

### Endpoint decorators (`apphelpers/rest/endpoint.py`)

All decorators **except `cache`** only set attributes on the function and return it
unchanged. `any_group_required`, `all_groups_required`, `groups_forbidden`,
`authorizer` and `ignore_site_ctx` also set `login_required`. Group arguments are
flattened, and `Enum` members become `.value`. `@ep.cache` returns a **new wrapper**,
which `functools.wraps` gives the original's `__dict__`. That is why stacking order
works today. Don't break this: decorators that run after `@ep.cache` set attributes on
the wrapper, and `build()` reads them from there.

## 3. Footguns (read before touching auth, caching or transactions)

- **`@ep.cache` keys come only from the function's bound parameters**
  (`namespace:func_id:sha256(params)[:16]`), never from the session. Parameter
  types are checked when the decorator runs: only JSON-safe types are accepted
  (see `_unsupported_type_reason` in `rest/cache.py` and `docs/api_caching.md`),
  so `User`, `Request` and similar raise `TypeError`. A `login_required` cached
  endpoint that returns per-user data must still take the user id
  (`user_id: AuthParams.user_id`) as a parameter, or one user's response is served
  to everyone. ACL checks still run on hits, because `access_wrapper` is outside
  the cache.
- **Cache entries have no Redis TTL.** `ttl` and `idle_ttl` are enforced only by
  `apphelpers.rest.cache.tick()`, which consumers schedule with Celery Beat.
  `ttl=None` on a function with parameters requires `idle_ttl`. Redis usage is
  bounded per function by `max_entries` (default 1000) and per entry by
  `MAX_PARAMS_BYTES`; beyond those, calls are served uncached. On the request path,
  Redis errors fall back to calling the handler and trip a 5 s circuit breaker.
  Keep these guarantees when changing the cache.
- **One cache per process.** Specs (`_registered_specs`, keyed by `key_prefix` or
  `module.qualname`) and framework-wrapped compute functions (`_compute_fns`) live
  in module-level registries, and `APIFactory` falls back to `get_api_cache()`.
  The Celery worker must import the endpoint modules. Two functions with the same
  `key_prefix` silently overwrite each other (known issue).
  `None` results under `not_found_on_none` raise 404 and are not cached on the
  request path. Exceptions are never cached.
- **Sync handlers behind `login_required` run on the event loop.** `access_wrapper` and
  the FastAPI Peewee `dbtransaction` wrapper are `async def` and call a sync `f`
  directly, so FastAPI's threadpool is bypassed. Blocking I/O in such handlers stalls
  the whole worker. (`@ep.cache` misses on sync functions do use
  `asyncio.to_thread`.) Don't make this worse; fixing it changes behavior, so discuss
  it first.
- **Two Redis decoding conventions.** Session connections must **not** use
  `decode_responses=True`, because session hash values are pickled bytes. Cached models
  (`utilities/caching*`) and `APICache` expect or force `decode_responses=True`. Don't
  share one client between them.
- **Import-time side effects.** `apphelpers.db` and `apphelpers.errors` pick a backend
  at import time and `print` it. If both are installed, Piccolo beats Peewee and
  FastAPI beats Hug. In the dev venv both are installed, so `apphelpers.db` is Piccolo
  there, and Peewee tests import `apphelpers.db.peewee` directly.
  `apphelpers.loggers` creates `logs/` and writes `app.log` on import. `rest/fastapi.py`
  and `rest/common.py` import `honeybadger` only if `HONEYBADGER_API_KEY` is set.
- **`get_user_ip` raises `KeyError`** when `X-Forwarded-For` is missing, and the
  multi-site `site_id` must be an int. Both are relied on, so don't "fix" them
  silently.
- **`SessionDBHandler.extend_timeout`** extends `uid:<uid>` but not the site-bound
  `uid:<uid>:<site_ctx>` key.
- **`ReadWriteCachedModel.update()` calls `create()`**, which resets the TTL to
  `cls.timeout`. Prefer `in_batches=True` (`SCAN`) over `KEYS` in
  `count_matched_keys`/`delete_all`. `delete_all_secondary_keys` and
  `SessionDBHandler.destroy_all*` still use `KEYS`; don't call them on large
  production databases.
- **`notify_honeybadger`** deep-copies kwargs before filtering with
  `settings.HB_PARAM_FILTERS` and ignores Honeybadger's own HTTP 403. Errors with
  `report = False` (set it on subclasses for expected 4xx) are re-raised but not
  reported.

## 4. Public contracts (don't break)

- Redis keys: `session:<sid>` (hash of pickled values), `uid:<uid>`,
  `uid:<uid>:<site_ctx>`, `suid:<uid>` (set); cached models
  `<ns>:<key_fields…>`, `<ns>:_sk_:<secondary…>`; API cache
  `apicache:<func_id>[:<digest>]` (hash: `data`, `computed_at`, `hits`, `params`),
  `apicache:_idx_:<func_id>` (set), `<key>:lock`.
- `User` fields and `to_dict()`; `BaseError` (`report`, `status_code`, `detail`) and the
  `HTTP4xx` classes; `InvalidSessionError` being a 401.
- Decorator attribute names in `endpoint.py`; `AuthParams`, `BodyParams` (uses
  `Body(embed=True)`), `FormParams`, `QueryParams`, `RequestHeaders`, `json_body`,
  `raw_body`.
- `APIFactory` method names/kwargs, `list_routers()` ordering, `map_resource` 6-tuple
  `(get_collection, add, replace, get, update, delete)`.

## 5. Where things live

| Path | What |
| ---- | ---- |
| `rest/fastapi.py` | `APIFactory`, auth `APIRoute` classes, wrappers, param annotations, `whoami` |
| `rest/endpoint.py` | `ep.*` decorators |
| `rest/cache.py` | `APICache`, `CacheSpec`, `configure_api_cache`, `tick`/`atick`, Lua scripts. User docs: `docs/api_caching.md` |
| `rest/hug.py` | legacy Hug factory |
| `rest/common.py` | `User`, `phony`, `notify_honeybadger` |
| `sessions.py`, `async_sessions.py` | `SessionDBHandler` |
| `db/{peewee,async_peewee,piccolo}.py` | pools, base models, `dbtransaction(_ctx)`, setup/destroy helpers |
| `errors/{fastapi,hug}.py` | `BaseError` + HTTP errors |
| `utilities/caching.py`, `async_caching.py` | declarative Redis cached models |
| `utilities/celery.py` | `Celery` subclass (`add_periodic_task`, `task_with_apply_async`) |
| `utilities/email.py` | `format_msg`, `send_email` |
| `socialauth/` | Apple / Facebook / Google token verification |
| `loggers.py`, `context.py` | `app_logger`/`api_logger`; thread-local `current` |

## 6. Testing

Services: PostgreSQL `postgres:postgres@localhost:5432/defaultdb` and Redis
`localhost:6379` (db 1 for sessions). Start them with `docker-compose up -d`. If another
project's Postgres already holds :5432, the DB tests fail with password errors, not
code errors.

```bash
pip install -r requirements_dev.txt -e .     # Python 3.10
export SETTINGS_DIR=.                         # converge loads default_settings.py; tests `import settings`
pytest fastapi_tests                          # FastAPI + Piccolo + API cache (asyncio_mode=auto, session loop)
pytest tests                                  # Hug, sessions, cached models, Peewee, async Peewee, Piccolo, API cache
pytest tests/test_api_cache.py -k tick -q     # single file / test
```

- Run the two directories **separately**: they use different pytest configs and web
  frameworks. Don't use `make test`, `make lint` or `tox`; they are stale (nose, py36,
  root-level pytest).
- Where tests go: REST/ACL behavior in `fastapi_tests/test_rest.py` (endpoints in
  `fastapi_tests/app/endpoints.py`); cache in **both** `fastapi_tests/test_api_cache.py`
  (through `APIFactory`) and `tests/test_api_cache.py` (unit, sync + async); session and
  cached-model changes in both the sync and async test files.
- Tests share one Redis and one Postgres. Clean up the keys and rows you create, and
  don't rely on test order.

## 7. Definition of done

1. Both suites pass (or you state which tests couldn't run and why).
2. `pre-commit run --all-files` passes (black 24.8, flake8 with `max-line-length=88`
   and `extend-ignore=E203,E712,E402`, EOF/whitespace fixers). isort is configured
   in `pyproject.toml` but **not** run by CI, so don't reorder imports in files you
   aren't otherwise changing.
3. Sync/async twins updated together, with tests.
4. User-facing changes get a `CHANGELOG.rst` entry. Larger features also update
   `docs/` (as `docs/api_caching.md` does for caching).
5. Versioning follows existing practice: the feature change bumps the version and adds
   the dated `CHANGELOG.rst` entry in the same change. Bump only when asked, and use
   `bumpversion minor|patch` (`.bumpversion.cfg` updates `pyproject.toml` and
   `apphelpers/__init__.py`; ignore the stale section in `setup.cfg`).
