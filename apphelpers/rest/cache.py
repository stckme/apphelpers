from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import wraps
import hashlib
import inspect
import json
import logging
import secrets
import threading
import time
from typing import Any, Callable, Iterable, Optional

try:
    from fastapi.encoders import jsonable_encoder as _fastapi_jsonable_encoder
except ImportError:
    _fastapi_jsonable_encoder = None


DEFAULT_KEY_PREFIX = "apicache"
DEFAULT_LOCK_TIMEOUT = 30.0
DEFAULT_WAIT_TIMEOUT = 30.0
DEFAULT_WAIT_POLL_INTERVAL = 0.05
MAX_WAIT_POLL_INTERVAL = 0.25

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

# Atomically increment hit count and return cached payload only if the entry exists.
_HIT_AND_GET_LUA = """
if redis.call("hexists", KEYS[1], "data") == 1 then
    redis.call("hincrby", KEYS[1], "hits", 1)
    return redis.call("hget", KEYS[1], "data")
else
    return nil
end
"""

# Atomically delete the cache entry only when it has zero hits (and prune index set).
_DELETE_IF_NO_HITS_LUA = """
if redis.call("exists", KEYS[1]) == 0 then
    if KEYS[2] then
        redis.call("srem", KEYS[2], KEYS[1])
    end
    return 0
end
local hits = tonumber(redis.call("hget", KEYS[1], "hits") or "0")
if hits == 0 then
    local removed = redis.call("del", KEYS[1])
    if KEYS[2] then
        redis.call("srem", KEYS[2], KEYS[1])
    end
    return removed
end
return 0
"""

_META_FIELDS = ("computed_at", "hits", "params")

_PORTABLE_CONN_KEYS = (
    "host",
    "port",
    "db",
    "username",
    "password",
    "unix_socket_path",
    "socket_timeout",
    "socket_connect_timeout",
    "socket_keepalive",
    "ssl",
    "ssl_certfile",
    "ssl_keyfile",
    "ssl_cert_reqs",
    "ssl_ca_certs",
    "ssl_check_hostname",
    "encoding",
    "encoding_errors",
    "client_name",
    "protocol",
)


@dataclass(frozen=True)
class CacheSpec:
    """Configuration attached to a function decorated with ``@ep.cache``."""

    func: Callable[..., Any]
    ttl: Optional[float] = None
    idle_ttl: Optional[float] = None
    key_prefix: Optional[str] = None
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT

    def __post_init__(self) -> None:
        if self.ttl is not None and self.ttl <= 0:
            raise ValueError("ttl must be a positive number of seconds or None")
        if self.idle_ttl is not None and self.idle_ttl <= 0:
            raise ValueError("idle_ttl must be a positive number of seconds or None")
        if self.lock_timeout <= 0:
            raise ValueError("lock_timeout must be positive")
        if self.wait_timeout <= 0:
            raise ValueError("wait_timeout must be positive")

    @property
    def func_id(self) -> str:
        return self.key_prefix or f"{self.func.__module__}.{self.func.__qualname__}"

    @property
    def has_parameters(self) -> bool:
        return bool(inspect.signature(self.func).parameters)


def _to_jsonable(value: Any) -> Any:
    if _fastapi_jsonable_encoder is not None:
        return _fastapi_jsonable_encoder(value)
    return value


def _decode_str(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _deserialize_data(raw: Any) -> tuple[bool, Any]:
    if raw is None:
        return False, None
    try:
        return True, json.loads(_decode_str(raw))
    except (TypeError, ValueError):
        return False, None


def _bind_canonical_params(
    spec: CacheSpec, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    sig = inspect.signature(spec.func)
    bound = sig.bind(*args, **kwargs)
    bound.apply_defaults()
    return _to_jsonable(dict(bound.arguments))


def build_cache_key(
    spec: CacheSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    namespace: str = DEFAULT_KEY_PREFIX,
) -> tuple[str, str]:
    """Return ``(redis_key, canonical_params_json)`` for a function call."""
    params = _bind_canonical_params(spec, args, kwargs)
    params_json = json.dumps(params, sort_keys=True, separators=(",", ":"))
    if not params:
        return f"{namespace}:{spec.func_id}", params_json

    digest = hashlib.sha256(params_json.encode("utf-8")).hexdigest()[:16]
    return f"{namespace}:{spec.func_id}:{digest}", params_json


def _index_key(spec: CacheSpec, namespace: str) -> str:
    return f"{namespace}:_idx_:{spec.func_id}"


def _parse_meta(key: str, raw_values: list[Any]) -> Optional[dict[str, Any]]:
    if len(raw_values) != 3 or raw_values[0] is None:
        return None
    computed_at_raw, hits_raw, params_raw = raw_values
    try:
        computed_at = float(_decode_str(computed_at_raw))
        hits = int(_decode_str(hits_raw)) if hits_raw is not None else 0
        params = json.loads(_decode_str(params_raw)) if params_raw is not None else {}
    except (TypeError, ValueError):
        return None
    return {
        "key": key,
        "hits": hits,
        "computed_at": computed_at,
        "age": max(0.0, time.time() - computed_at),
        "params": params,
    }


def _extract_conn_kwargs(client: Any) -> dict[str, Any]:
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None)
    if not isinstance(kwargs, dict):
        raise TypeError(
            "Unable to derive Redis connection parameters from provided client"
        )
    params = {k: kwargs[k] for k in _PORTABLE_CONN_KEYS if k in kwargs}
    if "path" in kwargs and "unix_socket_path" not in params:
        params["unix_socket_path"] = kwargs["path"]
    conn_cls = getattr(pool, "connection_class", None)
    if conn_cls is not None and "SSL" in conn_cls.__name__:
        params["ssl"] = True
    return params


def _decide_tick_action(spec: CacheSpec, entry: dict[str, Any]) -> str:
    """Return ``'rebuild'``, ``'delete'``, or ``'skip'`` for a cached entry."""
    if spec.ttl is None:
        if (
            spec.idle_ttl is not None
            and entry["age"] >= spec.idle_ttl
            and entry["hits"] == 0
        ):
            return "delete"
        return "skip"

    if entry["age"] < spec.ttl:
        return "skip"
    return "delete" if entry["hits"] == 0 else "rebuild"


def _can_bind(spec: CacheSpec, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    try:
        inspect.signature(spec.func).bind(*args, **kwargs)
        return True
    except TypeError:
        return False


class APICache:
    """Redis-backed API response cache with hit stats, safe delete, and periodic tick.

    - Responses are stored as Redis Hashes (``data``, ``computed_at``, ``hits``,
      ``params``) with **no Redis TTL** so stored entries never expire.
    - First request builds the cache lazily under a distributed single-flight lock;
      concurrent callers wait until the response is available.
    - Subsequent hits atomically increment ``hits`` and return the cached JSON.
    - ``func.recompute(*args, **kwargs)`` forces an immediate rebuild and clears stats.
    - ``func.stats(*args, **kwargs)`` inspects hit stats and entry metadata.
    - ``func.delete(*args, **kwargs)`` deletes an entry only when ``hits == 0``.
    - ``tick()`` / ``atick()`` (intended for a periodic Celery Beat task) checks all
      registered ``@ep.cache`` functions: entries past ``ttl`` are rebuilt when
      ``hits > 0`` (clearing stats) or auto-deleted when ``hits == 0``.
    """

    def __init__(
        self,
        redis_conn: Any,
        *,
        debug: bool = False,
        logger: Optional[logging.Logger] = None,
        namespace: str = DEFAULT_KEY_PREFIX,
        db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
    ) -> None:
        self.debug = debug
        self.logger = logger
        self.namespace = namespace
        self.db_wrapper = db_wrapper

        self._conn_params: Optional[dict[str, Any]] = None
        self._async_client: Any = None
        self._async_client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sync_client: Any = None
        self._owns_async_client = False
        self._owns_sync_client = False

        if isinstance(redis_conn, dict):
            self._conn_params = dict(redis_conn)
        else:
            self._register_existing_client(redis_conn)

        self._compute_fns: dict[Callable[..., Any], Callable[..., Any]] = {}

        # In-process cold-miss single-flight events
        self._async_inflight: dict[str, asyncio.Event] = {}
        self._sync_lock = threading.Lock()
        self._sync_inflight: dict[str, threading.Event] = {}

    def _register_existing_client(self, client: Any) -> None:
        from redis import Redis as SyncRedis
        from redis.asyncio import Redis as AsyncRedis

        if isinstance(client, AsyncRedis):
            self._async_client = client
        elif isinstance(client, SyncRedis):
            self._sync_client = client
        else:
            raise TypeError(
                "redis_conn must be a connection params dict, "
                "redis.Redis, or redis.asyncio.Redis instance"
            )

    def _get_async_client(self) -> Any:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if (
            self._async_client is not None
            and self._owns_async_client
            and running_loop is not None
            and self._async_client_loop is not running_loop
        ):
            self._async_client = None
            self._async_client_loop = None

        if self._async_client is None:
            from redis.asyncio import Redis as AsyncRedis

            params = (
                dict(self._conn_params)
                if self._conn_params is not None
                else _extract_conn_kwargs(self._sync_client)
            )
            params.setdefault("decode_responses", True)
            self._async_client = AsyncRedis(**params)
            self._async_client_loop = running_loop
            self._owns_async_client = True
        return self._async_client

    def _get_sync_client(self) -> Any:
        if self._sync_client is None:
            from redis import Redis as SyncRedis

            params = (
                dict(self._conn_params)
                if self._conn_params is not None
                else _extract_conn_kwargs(self._async_client)
            )
            params.setdefault("decode_responses", True)
            self._sync_client = SyncRedis(**params)
            self._owns_sync_client = True
        return self._sync_client

    def register_compute_fn(
        self, spec: CacheSpec, compute_fn: Callable[..., Any]
    ) -> None:
        """Bind a framework-wrapped compute callable (e.g. with DB transaction)."""
        self._compute_fns[spec.func] = compute_fn

    def _log_hit(self, func_name: str, key: str) -> None:
        if not self.debug:
            return
        message = f"[APICache HIT] {func_name} ({key})"
        if self.logger is not None:
            self.logger.debug(message)
        print(message)

    def _log_error(self, message: str) -> None:
        if self.logger is not None:
            self.logger.exception(message)
        elif self.debug:
            print(f"[APICache ERROR] {message}")

    def cache_key_for(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
        """Return the Redis key that ``func(*args, **kwargs)`` maps to."""
        spec = _require_cache_spec(func)
        key, _ = build_cache_key(spec, args, kwargs, self.namespace)
        return key

    # ------------------------------------------------------------------
    # Async execution path (FastAPI routes & async functions)
    # ------------------------------------------------------------------

    async def _acall(
        self, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _awrite_entry(
        self,
        key: str,
        data: Any,
        params_json: str,
        spec: Optional[CacheSpec] = None,
    ) -> None:
        rconn = self._get_async_client()
        mapping = {
            "data": json.dumps(data),
            "computed_at": str(time.time()),
            "hits": "0",
            "params": params_json,
        }
        if spec is not None and spec.has_parameters:
            async with rconn.pipeline(transaction=True) as pipe:
                pipe.hset(key, mapping=mapping)
                pipe.sadd(_index_key(spec, self.namespace), key)
                await pipe.execute()
        else:
            await rconn.hset(key, mapping=mapping)

    async def _aread_meta(
        self, key: str, spec: Optional[CacheSpec] = None
    ) -> Optional[dict[str, Any]]:
        rconn = self._get_async_client()
        meta = _parse_meta(key, await rconn.hmget(key, *_META_FIELDS))
        if meta is None and spec is not None and spec.has_parameters:
            await rconn.srem(_index_key(spec, self.namespace), key)
        return meta

    async def _adelete_key(self, key: str, spec: CacheSpec, *, force: bool) -> bool:
        rconn = self._get_async_client()
        idx_key = _index_key(spec, self.namespace) if spec.has_parameters else None
        if force:
            if idx_key is not None:
                async with rconn.pipeline(transaction=True) as pipe:
                    pipe.delete(key)
                    pipe.srem(idx_key, key)
                    removed, _ = await pipe.execute()
                    return bool(removed)
            return bool(await rconn.delete(key))

        if idx_key is not None:
            return bool(await rconn.eval(_DELETE_IF_NO_HITS_LUA, 2, key, idx_key))
        return bool(await rconn.eval(_DELETE_IF_NO_HITS_LUA, 1, key))

    async def _ahit_and_get(self, key: str) -> tuple[bool, Any]:
        rconn = self._get_async_client()
        raw = await rconn.eval(_HIT_AND_GET_LUA, 1, key)
        return _deserialize_data(raw)

    async def _arelease_lock(self, lock_key: str, token: str) -> None:
        rconn = self._get_async_client()
        try:
            await rconn.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
        except Exception:
            self._log_error(f"Failed to release Redis lock {lock_key}")

    async def aget_or_compute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Return cached value (incrementing hit stats) or compute on cold miss."""
        key, params_json = build_cache_key(spec, args, kwargs, self.namespace)
        found, data = await self._ahit_and_get(key)
        if found:
            self._log_hit(spec.func.__qualname__, key)
            return data

        return await self._acompute_with_lock(
            spec, compute_fn, key, params_json, args, kwargs
        )

    async def _acompute_with_lock(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        params_json: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        rconn = self._get_async_client()
        lock_key = f"{key}:lock"
        lock_px = max(1, int(spec.lock_timeout * 1000))
        deadline = time.monotonic() + spec.wait_timeout
        poll_interval = DEFAULT_WAIT_POLL_INTERVAL

        while True:
            token = secrets.token_hex(16)
            acquired = await rconn.set(lock_key, token, nx=True, px=lock_px)
            if acquired:
                event = asyncio.Event()
                self._async_inflight[key] = event
                try:
                    found, data = await self._ahit_and_get(key)
                    if found:
                        self._log_hit(spec.func.__qualname__, key)
                        return data
                    result = await self._acall(compute_fn, args, kwargs)
                    encoded = _to_jsonable(result)
                    await self._awrite_entry(key, encoded, params_json, spec=spec)
                    return encoded
                finally:
                    await self._arelease_lock(lock_key, token)
                    event.set()
                    self._async_inflight.pop(key, None)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for cached value for "
                    f"{spec.func.__qualname__} ({key})"
                )

            local_event = self._async_inflight.get(key)
            if local_event is not None:
                try:
                    await asyncio.wait_for(
                        local_event.wait(),
                        timeout=min(remaining, poll_interval * 4),
                    )
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(min(remaining, poll_interval))
                poll_interval = min(poll_interval * 1.5, MAX_WAIT_POLL_INTERVAL)

            found, data = await self._ahit_and_get(key)
            if found:
                self._log_hit(spec.func.__qualname__, key)
                return data

    async def arecompute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Immediately execute ``compute_fn``, overwrite cache, and clear hit stats."""
        key, params_json = build_cache_key(spec, args, kwargs, self.namespace)
        result = await self._acall(compute_fn, args, kwargs)
        encoded = _to_jsonable(result)
        await self._awrite_entry(key, encoded, params_json, spec=spec)
        return encoded

    async def _alist_spec_keys(self, spec: CacheSpec) -> list[str]:
        rconn = self._get_async_client()
        if not spec.has_parameters:
            key = f"{self.namespace}:{spec.func_id}"
            return [key] if await rconn.exists(key) else []

        members = await rconn.smembers(_index_key(spec, self.namespace))
        return [_decode_str(member) for member in members]

    async def astats(
        self,
        spec: CacheSpec,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Return cache hit stats for a single call or all cached copies of ``spec``."""
        if args or kwargs or _can_bind(spec, args, kwargs):
            key, _ = build_cache_key(spec, args, kwargs, self.namespace)
            return await self._aread_meta(key, spec=spec)

        entries: list[dict[str, Any]] = []
        for key in await self._alist_spec_keys(spec):
            parsed = await self._aread_meta(key, spec=spec)
            if parsed is not None:
                entries.append(parsed)
        return {
            "total_hits": sum(entry["hits"] for entry in entries),
            "count": len(entries),
            "entries": entries,
        }

    async def adelete(
        self,
        spec: CacheSpec,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        force: bool = False,
    ) -> bool | int:
        """Delete cached entry (only when ``hits == 0`` unless ``force=True``)."""
        if args or kwargs or _can_bind(spec, args, kwargs):
            key, _ = build_cache_key(spec, args, kwargs, self.namespace)
            return await self._adelete_key(key, spec, force=force)

        deleted = 0
        for key in await self._alist_spec_keys(spec):
            deleted += int(await self._adelete_key(key, spec, force=force))
        return deleted

    # ------------------------------------------------------------------
    # Sync execution path (direct sync calls & Celery tasks)
    # ------------------------------------------------------------------

    def _write_entry(
        self,
        key: str,
        data: Any,
        params_json: str,
        spec: Optional[CacheSpec] = None,
    ) -> None:
        rconn = self._get_sync_client()
        mapping = {
            "data": json.dumps(data),
            "computed_at": str(time.time()),
            "hits": "0",
            "params": params_json,
        }
        if spec is not None and spec.has_parameters:
            with rconn.pipeline(transaction=True) as pipe:
                pipe.hset(key, mapping=mapping)
                pipe.sadd(_index_key(spec, self.namespace), key)
                pipe.execute()
        else:
            rconn.hset(key, mapping=mapping)

    def _read_meta(
        self, key: str, spec: Optional[CacheSpec] = None
    ) -> Optional[dict[str, Any]]:
        rconn = self._get_sync_client()
        meta = _parse_meta(key, rconn.hmget(key, *_META_FIELDS))
        if meta is None and spec is not None and spec.has_parameters:
            rconn.srem(_index_key(spec, self.namespace), key)
        return meta

    def _delete_key(self, key: str, spec: CacheSpec, *, force: bool) -> bool:
        rconn = self._get_sync_client()
        idx_key = _index_key(spec, self.namespace) if spec.has_parameters else None
        if force:
            if idx_key is not None:
                with rconn.pipeline(transaction=True) as pipe:
                    pipe.delete(key)
                    pipe.srem(idx_key, key)
                    removed, _ = pipe.execute()
                    return bool(removed)
            return bool(rconn.delete(key))

        if idx_key is not None:
            return bool(rconn.eval(_DELETE_IF_NO_HITS_LUA, 2, key, idx_key))
        return bool(rconn.eval(_DELETE_IF_NO_HITS_LUA, 1, key))

    def _hit_and_get(self, key: str) -> tuple[bool, Any]:
        rconn = self._get_sync_client()
        raw = rconn.eval(_HIT_AND_GET_LUA, 1, key)
        return _deserialize_data(raw)

    def _release_lock(self, lock_key: str, token: str) -> None:
        rconn = self._get_sync_client()
        try:
            rconn.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
        except Exception:
            self._log_error(f"Failed to release Redis lock {lock_key}")

    def get_or_compute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Synchronous counterpart to ``aget_or_compute``."""
        key, params_json = build_cache_key(spec, args, kwargs, self.namespace)
        found, data = self._hit_and_get(key)
        if found:
            self._log_hit(spec.func.__qualname__, key)
            return data

        return self._compute_with_lock(spec, compute_fn, key, params_json, args, kwargs)

    def _compute_with_lock(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        params_json: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        rconn = self._get_sync_client()
        lock_key = f"{key}:lock"
        lock_px = max(1, int(spec.lock_timeout * 1000))
        deadline = time.monotonic() + spec.wait_timeout
        poll_interval = DEFAULT_WAIT_POLL_INTERVAL

        while True:
            token = secrets.token_hex(16)
            acquired = rconn.set(lock_key, token, nx=True, px=lock_px)
            if acquired:
                event = threading.Event()
                with self._sync_lock:
                    self._sync_inflight[key] = event
                try:
                    found, data = self._hit_and_get(key)
                    if found:
                        self._log_hit(spec.func.__qualname__, key)
                        return data
                    result = compute_fn(*args, **kwargs)
                    encoded = _to_jsonable(result)
                    self._write_entry(key, encoded, params_json, spec=spec)
                    return encoded
                finally:
                    self._release_lock(lock_key, token)
                    event.set()
                    with self._sync_lock:
                        self._sync_inflight.pop(key, None)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for cached value for "
                    f"{spec.func.__qualname__} ({key})"
                )

            with self._sync_lock:
                local_event = self._sync_inflight.get(key)
            if local_event is not None:
                local_event.wait(timeout=min(remaining, poll_interval * 4))
            else:
                time.sleep(min(remaining, poll_interval))
                poll_interval = min(poll_interval * 1.5, MAX_WAIT_POLL_INTERVAL)

            found, data = self._hit_and_get(key)
            if found:
                self._log_hit(spec.func.__qualname__, key)
                return data

    def recompute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Synchronously execute ``compute_fn``, overwrite cache, and clear stats."""
        key, params_json = build_cache_key(spec, args, kwargs, self.namespace)
        result = compute_fn(*args, **kwargs)
        encoded = _to_jsonable(result)
        self._write_entry(key, encoded, params_json, spec=spec)
        return encoded

    def _list_spec_keys(self, spec: CacheSpec) -> list[str]:
        rconn = self._get_sync_client()
        if not spec.has_parameters:
            key = f"{self.namespace}:{spec.func_id}"
            return [key] if rconn.exists(key) else []

        members = rconn.smembers(_index_key(spec, self.namespace))
        return [_decode_str(member) for member in members]

    def stats(
        self,
        spec: CacheSpec,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Synchronously return cache hit stats for ``spec``."""
        if args or kwargs or _can_bind(spec, args, kwargs):
            key, _ = build_cache_key(spec, args, kwargs, self.namespace)
            return self._read_meta(key, spec=spec)

        entries: list[dict[str, Any]] = []
        for key in self._list_spec_keys(spec):
            parsed = self._read_meta(key, spec=spec)
            if parsed is not None:
                entries.append(parsed)
        return {
            "total_hits": sum(entry["hits"] for entry in entries),
            "count": len(entries),
            "entries": entries,
        }

    def delete(
        self,
        spec: CacheSpec,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        force: bool = False,
    ) -> bool | int:
        """Synchronously delete cached entry (only if ``hits == 0`` unless forced)."""
        if args or kwargs or _can_bind(spec, args, kwargs):
            key, _ = build_cache_key(spec, args, kwargs, self.namespace)
            return self._delete_key(key, spec, force=force)

        deleted = 0
        for key in self._list_spec_keys(spec):
            deleted += int(self._delete_key(key, spec, force=force))
        return deleted

    # ------------------------------------------------------------------
    # Endpoint wrapping & periodic tick (Celery / async)
    # ------------------------------------------------------------------

    def wrap_endpoint(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        *,
        outer_func: Optional[Callable[..., Any]] = None,
    ) -> Callable[..., Any]:
        """Wrap an endpoint callable for FastAPI route execution."""
        target = outer_func or spec.func

        @wraps(target)
        async def cached_endpoint(*args: Any, **kwargs: Any) -> Any:
            return await self.aget_or_compute(spec, compute_fn, args, kwargs)

        return cached_endpoint

    def _resolve_specs(
        self, funcs: Optional[Iterable[Callable[..., Any]]]
    ) -> list[CacheSpec]:
        if funcs is None:
            return list(_registered_specs.values())
        return [_require_cache_spec(func) for func in funcs]

    def _wrap_for_tick(
        self,
        spec: CacheSpec,
        db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]],
    ) -> Callable[..., Any]:
        fn = self._compute_fns.get(spec.func, spec.func)
        wrapper = db_wrapper if db_wrapper is not None else self.db_wrapper
        return wrapper(fn) if wrapper is not None else fn

    def _sync_invoke_for_tick(
        self, fn: Callable[..., Any], params: dict[str, Any]
    ) -> Any:
        if inspect.iscoroutinefunction(fn):
            return asyncio.run(fn(**params))
        return fn(**params)

    def tick(
        self,
        funcs: Optional[Iterable[Callable[..., Any]]] = None,
        *,
        db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
    ) -> dict[str, int]:
        """Inspect cached entries and rebuild stale active keys or delete unused ones.

        Designed to be registered as a periodic Celery Beat task. For every cached
        entry belonging to a ``@ep.cache`` function:
        - When ``ttl`` has elapsed and ``hits > 0``: rebuilds under a distributed lock
          and resets ``hits`` to ``0``.
        - When ``ttl`` has elapsed (or ``idle_ttl`` for ``ttl=None``) and ``hits == 0``:
          atomically deletes the unused entry without rebuilding.
        """
        rconn = self._get_sync_client()
        summary = {"checked": 0, "rebuilt": 0, "deleted": 0, "skipped": 0, "errors": 0}

        for spec in self._resolve_specs(funcs):
            if spec.ttl is None and spec.idle_ttl is None:
                continue

            compute_fn = self._wrap_for_tick(spec, db_wrapper)
            for key in self._list_spec_keys(spec):
                entry = self._read_meta(key, spec=spec)
                if entry is None:
                    continue
                summary["checked"] += 1

                action = _decide_tick_action(spec, entry)
                if action == "skip":
                    continue
                if action == "delete":
                    if self._delete_key(key, spec, force=False):
                        summary["deleted"] += 1
                    else:
                        summary["skipped"] += 1
                    continue

                lock_key = f"{key}:lock"
                lock_px = max(1, int(spec.lock_timeout * 1000))
                token = secrets.token_hex(16)
                if not rconn.set(lock_key, token, nx=True, px=lock_px):
                    summary["skipped"] += 1
                    continue

                try:
                    latest = self._read_meta(key, spec=spec)
                    if latest is None or _decide_tick_action(spec, latest) != "rebuild":
                        summary["skipped"] += 1
                        continue
                    params = latest["params"]
                    params_json = json.dumps(
                        params, sort_keys=True, separators=(",", ":")
                    )
                    result = self._sync_invoke_for_tick(compute_fn, params)
                    self._write_entry(key, _to_jsonable(result), params_json, spec=spec)
                    summary["rebuilt"] += 1
                except Exception as exc:
                    summary["errors"] += 1
                    self._log_error(
                        f"Cache tick rebuild failed for "
                        f"{spec.func.__qualname__} ({key}): {exc}"
                    )
                finally:
                    self._release_lock(lock_key, token)

        return summary

    async def atick(
        self,
        funcs: Optional[Iterable[Callable[..., Any]]] = None,
        *,
        db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
    ) -> dict[str, int]:
        """Async counterpart to ``tick()``."""
        rconn = self._get_async_client()
        summary = {"checked": 0, "rebuilt": 0, "deleted": 0, "skipped": 0, "errors": 0}

        for spec in self._resolve_specs(funcs):
            if spec.ttl is None and spec.idle_ttl is None:
                continue

            compute_fn = self._wrap_for_tick(spec, db_wrapper)
            for key in await self._alist_spec_keys(spec):
                entry = await self._aread_meta(key, spec=spec)
                if entry is None:
                    continue
                summary["checked"] += 1

                action = _decide_tick_action(spec, entry)
                if action == "skip":
                    continue
                if action == "delete":
                    if await self._adelete_key(key, spec, force=False):
                        summary["deleted"] += 1
                    else:
                        summary["skipped"] += 1
                    continue

                lock_key = f"{key}:lock"
                lock_px = max(1, int(spec.lock_timeout * 1000))
                token = secrets.token_hex(16)
                if not await rconn.set(lock_key, token, nx=True, px=lock_px):
                    summary["skipped"] += 1
                    continue

                try:
                    latest = await self._aread_meta(key, spec=spec)
                    if latest is None or _decide_tick_action(spec, latest) != "rebuild":
                        summary["skipped"] += 1
                        continue
                    params = latest["params"]
                    params_json = json.dumps(
                        params, sort_keys=True, separators=(",", ":")
                    )
                    result = await self._acall(compute_fn, (), params)
                    await self._awrite_entry(
                        key, _to_jsonable(result), params_json, spec=spec
                    )
                    summary["rebuilt"] += 1
                except Exception as exc:
                    summary["errors"] += 1
                    self._log_error(
                        f"Cache tick rebuild failed for "
                        f"{spec.func.__qualname__} ({key}): {exc}"
                    )
                finally:
                    await self._arelease_lock(lock_key, token)

        return summary

    async def close(self) -> None:
        """Close owned Redis connections."""
        if self._owns_async_client and self._async_client is not None:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if (
                self._async_client_loop is None
                or self._async_client_loop is running_loop
            ):
                await self._async_client.aclose()
            self._async_client = None
            self._async_client_loop = None
            self._owns_async_client = False

        if self._owns_sync_client and self._sync_client is not None:
            self._sync_client.close()
            self._sync_client = None
            self._owns_sync_client = False


# ----------------------------------------------------------------------
# Default module-level cache registry (used by @ep.cache & tick())
# ----------------------------------------------------------------------

_default_cache: Optional[APICache] = None
_registered_specs: dict[str, CacheSpec] = {}


def configure_api_cache(
    redis_conn: Any,
    *,
    debug: bool = False,
    logger: Optional[logging.Logger] = None,
    namespace: str = DEFAULT_KEY_PREFIX,
    db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
) -> APICache:
    """Configure and return the shared default ``APICache`` instance."""
    global _default_cache
    _default_cache = APICache(
        redis_conn,
        debug=debug,
        logger=logger,
        namespace=namespace,
        db_wrapper=db_wrapper,
    )
    return _default_cache


def get_api_cache() -> APICache:
    """Return the configured default ``APICache`` or raise ``RuntimeError``."""
    if _default_cache is None:
        raise RuntimeError(
            "API cache is not configured. Call api_factory.setup_cache(...) "
            "or configure_api_cache(...) first."
        )
    return _default_cache


def reset_api_cache(*, clear_registry: bool = False) -> None:
    """Clear the default ``APICache`` instance (and optionally the func registry)."""
    global _default_cache
    _default_cache = None
    if clear_registry:
        _registered_specs.clear()


def get_registered_specs() -> dict[str, CacheSpec]:
    """Return a copy of all registered ``@ep.cache`` specs."""
    return dict(_registered_specs)


def tick(
    funcs: Optional[Iterable[Callable[..., Any]]] = None,
    *,
    db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
) -> dict[str, int]:
    """Run one cache maintenance tick (suitable as a Celery Beat periodic task)."""
    return get_api_cache().tick(funcs=funcs, db_wrapper=db_wrapper)


async def atick(
    funcs: Optional[Iterable[Callable[..., Any]]] = None,
    *,
    db_wrapper: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
) -> dict[str, int]:
    """Async counterpart to ``tick()``."""
    return await get_api_cache().atick(funcs=funcs, db_wrapper=db_wrapper)


def _require_cache_spec(func: Callable[..., Any]) -> CacheSpec:
    spec = getattr(func, "_api_cache_spec", None)
    if not isinstance(spec, CacheSpec):
        raise ValueError(
            f"{getattr(func, '__qualname__', func)} is not decorated with @ep.cache"
        )
    return spec


def make_cached_callable(
    func: Callable[..., Any],
    *,
    ttl: Optional[float] = None,
    idle_ttl: Optional[float] = None,
    key_prefix: Optional[str] = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
) -> Callable[..., Any]:
    """Create a cached wrapper with ``recompute``, ``stats``, and ``delete``."""
    spec = CacheSpec(
        func=func,
        ttl=ttl,
        idle_ttl=idle_ttl,
        key_prefix=key_prefix,
        lock_timeout=lock_timeout,
        wait_timeout=wait_timeout,
    )
    _registered_specs[spec.func_id] = spec

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            return await get_api_cache().aget_or_compute(spec, func, args, kwargs)

        async def async_recompute(*args: Any, **kwargs: Any) -> Any:
            return await get_api_cache().arecompute(spec, func, args, kwargs)

        async def async_stats(*args: Any, **kwargs: Any) -> Optional[dict[str, Any]]:
            return await get_api_cache().astats(spec, args, kwargs)

        async def async_delete(
            *args: Any, force: bool = False, **kwargs: Any
        ) -> bool | int:
            return await get_api_cache().adelete(spec, args, kwargs, force=force)

        async_wrapper._api_cache_spec = spec  # type: ignore[attr-defined]
        async_wrapper.recompute = async_recompute  # type: ignore[attr-defined]
        async_wrapper.stats = async_stats  # type: ignore[attr-defined]
        async_wrapper.delete = async_delete  # type: ignore[attr-defined]
        return async_wrapper

    @wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        return get_api_cache().get_or_compute(spec, func, args, kwargs)

    def sync_recompute(*args: Any, **kwargs: Any) -> Any:
        return get_api_cache().recompute(spec, func, args, kwargs)

    def sync_stats(*args: Any, **kwargs: Any) -> Optional[dict[str, Any]]:
        return get_api_cache().stats(spec, args, kwargs)

    def sync_delete(*args: Any, force: bool = False, **kwargs: Any) -> bool | int:
        return get_api_cache().delete(spec, args, kwargs, force=force)

    sync_wrapper._api_cache_spec = spec  # type: ignore[attr-defined]
    sync_wrapper.recompute = sync_recompute  # type: ignore[attr-defined]
    sync_wrapper.stats = sync_stats  # type: ignore[attr-defined]
    sync_wrapper.delete = sync_delete  # type: ignore[attr-defined]
    return sync_wrapper
