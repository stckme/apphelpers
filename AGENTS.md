# AGENTS.md

Guidance for AI coding agents working in `apphelpers` — a lightweight Python library of shared backend primitives for REST API services (FastAPI primary, legacy Hug also supported), Redis sessions/caching, PostgreSQL ORMs (Peewee, Async Peewee, Piccolo), Celery, logging, email, and social authentication.

## Repository Layout

- `apphelpers/` — Library package
  - `rest/endpoint.py` — Framework-agnostic endpoint metadata decorators (`login_required`, `login_optional`, `skip_authorization`, `auth_by_cookie_or_header`, `any_group_required`, `all_groups_required`, `groups_forbidden`, `authorizer`, `ignore_site_ctx`, `not_found_on_none`, `response_model`, `skip_dbtransaction`)
  - `rest/fastapi.py` — FastAPI `APIFactory`, auth `APIRoute` subclasses, annotated parameter types (`AuthParams`, `BodyParams`, `FormParams`, `QueryParams`, `RequestHeaders`, `json_body`, `raw_body`), transaction/Honeybadger/404 wrappers, `whoami`
  - `rest/hug.py` — Legacy Hug `APIFactory`, directives, `whoami`
  - `rest/common.py` — `User` dataclass, `phony`, `notify_honeybadger`
  - `sessions.py` / `async_sessions.py` — Sync (`redis.Redis`) and async (`redis.asyncio.Redis`) `SessionDBHandler` with optional site-bound sessions (`site_ctx`)
  - `db/__init__.py` — Auto-detects Piccolo vs. Peewee at import time
  - `db/peewee.py` — Sync Peewee PostgreSQL pool (`PooledPostgresqlExtDatabase`), `create_base_model`, `dbtransaction`/`dbtransaction_ctx`, `created`, `enumify`, `dbc`, `URLField`, table setup/teardown helpers
  - `db/async_peewee.py` — Async Peewee PostgreSQL pool (`playhouse.pwasyncio.AsyncPostgresqlDatabase` + `asyncpg` + `greenlet`), `AsyncModel` base factory, async `dbtransaction`/`dbtransaction_ctx`, `dbc`, async setup/teardown helpers
  - `db/piccolo.py` — Piccolo `connection_pool_lifespan`, `dbtransaction`/`dbtransaction_ctx`, `BaseTable`, table setup/teardown helpers
  - `errors/__init__.py` — Auto-detects FastAPI vs. Hug error classes at import time
  - `errors/fastapi.py` / `errors/hug.py` — `BaseError` (with `report` flag for Honeybadger) and standard HTTP error subclasses
  - `utilities/caching.py` / `utilities/async_caching.py` — Declarative sync and async Redis cached models (JSON records, secondary keys, lookups, counters, and Redis hashes)
  - `utilities/celery.py` — `Celery` subclass with queue helpers, periodic task retries, and `task_with_apply_async`
  - `utilities/email.py` — `format_msg` (MIME + `html2text` fallback) and `send_email` (SMTP/STARTTLS + non-prod domain safety guard)
  - `socialauth/` — Standalone `apple.py`, `facebook.py`, `google.py` OAuth/JWT verification helpers
  - `loggers.py` — `build_api_logger` (`loguru`), `build_app_logger` (stdlib `logging`), and import-time `app_logger` / `api_logger`
  - `context.py` — Thread-local `current` and `set_context`
- `fastapi_tests/` — FastAPI + Piccolo + Honeybadger test suite (own `pytest.ini` with `asyncio_mode = auto` and session-scoped event loop)
- `tests/` — Hug REST, sync/async sessions, sync/async caching, Peewee, async Peewee, Piccolo, and service setup tests
- `default_settings.py` — Default `converge` settings loaded when `SETTINGS_DIR=.`
- `docker-compose.yml` — Local PostgreSQL and Redis services for running tests

## Architecture & Key Conventions

### 1. Minimal Core Dependencies & Import-Time Auto-Detection
- `pyproject.toml` intentionally declares minimal core dependencies (`loguru`, `google-auth`). Consumer services install only the optional libraries they use (FastAPI or Hug, Peewee/asyncpg or Piccolo, Redis, Celery, Honeybadger, PyJWT, etc.). **Do not** add optional framework/DB/client packages to `pyproject.toml` `dependencies`; add test/dev dependencies to `requirements_dev.txt`.
- Two `__init__.py` modules auto-detect installed backends via `try: ... except ImportError:`:
  - `apphelpers/db/__init__.py` tries `apphelpers.db.piccolo` first (`peewee_enabled = False`), falling back to `apphelpers.db.peewee` + `apphelpers.db.async_peewee` (`peewee_enabled = True`). **Gotcha:** when both `piccolo` and `peewee` are installed in the same dev/test environment, `apphelpers.db` selects Piccolo (`peewee_enabled = False`).
  - `apphelpers/errors/__init__.py` tries `apphelpers.errors.fastapi` first, falling back to `apphelpers.errors.hug`.

### 2. FastAPI `APIFactory` Patterns & Invariants
Typical consumer app setup order:
```python
api_factory = APIFactory(
    sessiondb_conn=sessiondb_conn,
    urls_prefix=...,
    site_identifier="site_id",
    auth_cookie_name="__s",
    auth_header_name="Authorization",
)
api_factory.setup_honeybadger_monitoring()
api_factory.setup_db_transaction(db)
setup_routes(api_factory)

app = fastapi.FastAPI(lifespan=lifespan)
for router in api_factory.list_routers():
    app.include_router(router)
```

Key invariants to preserve:
- **Setup before route registration:** `setup_honeybadger_monitoring()`, `setup_db_transaction(db)`, and `enable_multi_site(...)` must run before routes are registered, because `build()` binds `self.access_wrapper`, `self.honeybadger_wrapper`, and `self.db_tr_wrapper` when each route is registered.
- **Router order:** `list_routers()` returns auth routers before `unsecure_router` — preserve this ordering.
- **Secure by default (FastAPI):** When `sessiondb_conn` is configured, endpoints default to `login_required = True` unless decorated with `@ep.skip_authorization` or `@ep.login_optional`. When sessions are not configured, endpoints route through `unsecure_router`. (Legacy Hug defaults to public unless decorated.)
- **Attribute-only decorators:** Decorators in `apphelpers.rest.endpoint` set attributes on the endpoint function and return the original function unwrapped. Group decorators (`any_group_required`, `all_groups_required`, `groups_forbidden`), `authorizer`, and `ignore_site_ctx` all imply `login_required`. `Enum` members passed to group decorators are automatically unpacked to `.value`.
- **Wrapper nesting order in `build()` is critical:**
  `access_wrapper(honeybadger_wrapper(raise_not_found_on_none(db_tr_wrapper(f))))`
  `access_wrapper` injects `_request: Request` into the handler signature and must remain outermost so FastAPI passes `_request` and auth/ACL checks run before DB transactions or Honeybadger reporting.
- **Multi-site & site-bound sessions:** When `site_identifier` is set, `multisite_access_wrapper` extracts that route kwarg, enforces `user.site_ctx == site_id` for site-bound sessions (unless `@ep.ignore_site_ctx` is present), and unions `user.groups` with `user.site_groups.get(site_id, [])`.
- **URL handling & `map_resource`:** Relative paths (not starting with `/`) are prefixed with `urls_prefix`; trailing slashes are stripped in FastAPI. `map_resource(collection_url, handlers=(get_collection, add, replace, get, update, delete), id_field="id")` maps a 6-tuple of optional handlers.
- **Transactions:**
  - Sync Peewee: wraps handler with `dbtransaction(db)`.
  - Async Peewee (`AsyncPostgresqlDatabase`): wraps handler with `async_dbtransaction(db)`. If the endpoint handler is synchronous (`def`), it executes via `await db.run(f, *args, **kwargs)` inside a greenlet so sync Peewee calls bridge cleanly onto the async connection. Consumers must call `await db.close_pool()` in their FastAPI `lifespan` teardown.
  - Piccolo: attaches `Depends` transaction dependency to dedicated `*_with_dbtransaction` routers.
  - Any endpoint can opt out via `@ep.skip_dbtransaction`.
- **Response models & parameter annotations:** `@ep.response_model(Schema)` sets `response_model` and defaults `response_model_exclude_unset=True`. Prefer keeping `AuthParams`, `BodyParams` (uses `Body(embed=True)`), `FormParams`, `QueryParams`, `RequestHeaders`, `json_body`, and `raw_body` backwards-compatible.

### 3. Sync / Async Module Parity
Maintain behavioral and API parity across parallel sync/async modules whenever fixing bugs or adding features (and add tests to both suites):
- `apphelpers/sessions.py` ↔ `apphelpers/async_sessions.py`
- `apphelpers/utilities/caching.py` ↔ `apphelpers/utilities/async_caching.py`
- `apphelpers/db/peewee.py` ↔ `apphelpers/db/async_peewee.py`

### 4. Database, Sessions, Caching & Errors Specifics
- **Peewee compatibility:** `db/peewee.py` supports both `peewee>=4.0.1` (`playhouse.postgres_ext.PooledPostgresqlExtDatabase`) and older versions (`playhouse.pool.PooledPostgresqlExtDatabase`), plus `register_hstore` and `sslmode`. `db/async_peewee.py` uses Python 3.10+ `match`/`case` for SSL context construction (`verify-full`/`verify-ca`/`require`).
- **Sessions Redis layout:** Session hashes live at `session:<sid>` (values are pickled); reverse lookups live at `uid:<uid>` or `uid:<uid>:<site_ctx>`; site-bound session keys per user are tracked in Redis set `suid:<uid>`.
- **Cached models:** Subclasses declare class attributes `connection`, `ns`, `key_fields` (may be empty `()` for singletons), optional `secondary_key_fields`, and optional `timeout`. Connections are expected to use `decode_responses=True`. Secondary keys use `<ns>:_sk_:<fields>`. Prefer `in_batches=True` (the default) for `count_matched_keys` / `delete_all` to use `scan_iter` instead of blocking `KEYS`. Note `update()` calls `create()`, resetting TTL to `cls.timeout`.
- **Errors & Honeybadger:** Consumers subclass `BaseError` and set `report = False` for expected 4xx/domain errors so `honeybadger_wrapper` skips alerting. `notify_honeybadger` deep-copies kwargs before filtering with `settings.HB_PARAM_FILTERS` (avoid mutating caller kwargs) and intentionally swallows HTTP 403 responses from Honeybadger so real application exceptions are not masked.

### 5. `converge.settings` Boundary
- Modules that read `from converge import settings`: `loggers.py`, `rest/common.py`, `rest/fastapi.py`, `rest/hug.py`, `utilities/email.py`.
- Modules intentionally **decoupled** from `converge.settings`: `socialauth/*`, `sessions.py`, `async_sessions.py`, `db/*`, `utilities/caching.py`, `utilities/async_caching.py`, `utilities/celery.py`. Keep them settings-free — pass configuration explicitly as arguments.
- `loggers.py` initializes `app_logger` (creating `APP_LOGGER.LOGDIR` or `logs/`) at import time.
- `utilities/email.py` filters recipients against `settings.INTERNAL_EMAIL_DOMAINS` whenever `settings.DEBUG` is True or `settings.APP_MODE != "prod"`. Never weaken this safeguard.

## Development, Testing & Linting

### Backing Services
Tests require PostgreSQL (`defaultdb`, user/password `postgres`/`postgres`, port `5432`) and Redis (port `6379`):
```bash
docker-compose up -d
```

### Running Tests
Set `SETTINGS_DIR=.` (loads `default_settings.py`) and run the two test directories **separately** (they use different pytest/asyncio configurations and web frameworks):
```bash
export SETTINGS_DIR=.
pytest fastapi_tests
pytest tests
```

### Formatting & Linting
CI runs `pre-commit run --all-files` (Python 3.10 in `.github/workflows/tests.yml`). Configured tools:
- `black` (line length 88)
- `flake8` (`.flake8`: `max-line-length = 88`, `extend-ignore = E203,E712,E402`, `exclude = docs`)
- `isort` (`profile = "black"`, `multi_line_output = 3`)
- `end-of-file-fixer`, `trailing-whitespace`

Run before finishing changes:
```bash
flake8 apphelpers tests fastapi_tests
black --check apphelpers tests fastapi_tests
# or:
pre-commit run --all-files
```

## Versioning & Releases

- Version is tracked in `pyproject.toml` and `apphelpers/__init__.py` and managed via `.bumpversion.cfg` (note `setup.cfg` contains a legacy `[bumpversion:file:setup.py]` section; `.bumpversion.cfg` is authoritative).
- Document user-facing changes in `CHANGELOG.rst`.
- Treat exported symbols, decorator attributes, `User` fields, `BaseError` behavior, and Redis key formats as public contracts relied on by downstream services — avoid breaking changes without clear coordination.
