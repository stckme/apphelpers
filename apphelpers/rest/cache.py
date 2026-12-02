from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
import hashlib
import inspect
import json
import logging
import secrets
import threading
import time
from typing import Any, Callable, Optional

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


@dataclass(frozen=True)
class CacheSpec:
    """Configuration attached to a function decorated with ``@ep.cache``."""

    func: Callable[..., Any]
    ttl: Optional[float] = None
    key_prefix: Optional[str] = None
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT

    def __post_init__(self) -> None:
        if self.ttl is not None and self.ttl <= 0:
            raise ValueError("ttl must be a positive number of seconds or None")
        if self.lock_timeout <= 0:
            raise ValueError("lock_timeout must be positive")
        if self.wait_timeout <= 0:
            raise ValueError("wait_timeout must be positive")


@dataclass(frozen=True)
class _CacheEntry:
    data: Any
    computed_at: float

    def is_stale(self, ttl: Optional[float], now: Optional[float] = None) -> bool:
        if ttl is None:
            return False
        current = time.time() if now is None else now
        return (current - self.computed_at) >= ttl


@dataclass(frozen=True)
class _RefreshTarget:
    spec: CacheSpec
    compute_fn: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    cache_key: str
    interval: float


def _to_jsonable(value: Any) -> Any:
    if _fastapi_jsonable_encoder is not None:
        return _fastapi_jsonable_encoder(value)
    return value


def _serialize_entry(data: Any, computed_at: float) -> str:
    return json.dumps({"data": data, "computed_at": computed_at})


def _deserialize_entry(raw: Any) -> Optional[_CacheEntry]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(payload, dict)
        or "data" not in payload
        or "computed_at" not in payload
    ):
        return None
    try:
        computed_at = float(payload["computed_at"])
    except (TypeError, ValueError):
        return None
    return _CacheEntry(data=payload["data"], computed_at=computed_at)


def build_cache_key(
    spec: CacheSpec,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    namespace: str = DEFAULT_KEY_PREFIX,
) -> str:
    """Build a deterministic Redis key from a function and its canonical arguments."""
    func_id = spec.key_prefix or f"{spec.func.__module__}.{spec.func.__qualname__}"
    sig = inspect.signature(spec.func)
    bound = sig.bind(*args, **kwargs)
    bound.apply_defaults()

    if not bound.arguments:
        return f"{namespace}:{func_id}"

    canonical = json.dumps(
        _to_jsonable(dict(bound.arguments)),
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{namespace}:{func_id}:{digest}"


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


class APICache:
    """Redis-backed Stale-While-Revalidate cache for FastAPI endpoints and functions.

    Stored entries never expire in Redis. When ``ttl`` is configured, reads past
    ``ttl`` immediately serve the cached response while triggering a single
    lock-guarded background recomputation. On a cold miss, concurrent callers
    wait for the single in-flight computation instead of stampeding the backend.
    """

    def __init__(
        self,
        redis_conn: Any,
        *,
        debug: bool = False,
        logger: Optional[logging.Logger] = None,
        namespace: str = DEFAULT_KEY_PREFIX,
    ) -> None:
        self.debug = debug
        self.logger = logger
        self.namespace = namespace

        self._conn_params: Optional[dict[str, Any]] = None
        self._async_client: Any = None
        self._sync_client: Any = None
        self._owns_async_client = False
        self._owns_sync_client = False

        if isinstance(redis_conn, dict):
            self._conn_params = dict(redis_conn)
        else:
            self._register_existing_client(redis_conn)

        self._compute_fns: dict[Callable[..., Any], Callable[..., Any]] = {}

        # Async coordination state
        self._async_inflight: dict[str, asyncio.Event] = {}
        self._async_refreshing: set[str] = set()
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Sync coordination state
        self._sync_lock = threading.Lock()
        self._sync_inflight: dict[str, threading.Event] = {}
        self._sync_refreshing: set[str] = set()

        # Periodic refresher state
        self._refresh_targets: dict[str, _RefreshTarget] = {}
        self._periodic_task: Optional[asyncio.Task[Any]] = None
        self._periodic_wakeup: Optional[asyncio.Event] = None
        self._periodic_stop: Optional[asyncio.Event] = None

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
        if self._async_client is None:
            from redis.asyncio import Redis as AsyncRedis

            params = (
                dict(self._conn_params)
                if self._conn_params is not None
                else _extract_conn_kwargs(self._sync_client)
            )
            params.setdefault("decode_responses", True)
            self._async_client = AsyncRedis(**params)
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

    def _resolve_compute_fn(self, spec: CacheSpec) -> Callable[..., Any]:
        return self._compute_fns.get(spec.func, spec.func)

    def _log_hit(self, func_name: str, key: str, *, stale: bool = False) -> None:
        if not self.debug:
            return
        status = "STALE HIT" if stale else "HIT"
        message = f"[APICache {status}] {func_name} ({key})"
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
        return build_cache_key(spec, args, kwargs, self.namespace)

    # ------------------------------------------------------------------
    # Async execution path (FastAPI routes, async functions, precompute)
    # ------------------------------------------------------------------

    async def _acall(
        self, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _aset_entry(self, key: str, data: Any) -> None:
        rconn = self._get_async_client()
        await rconn.set(key, _serialize_entry(data, time.time()))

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
        """Return cached value (triggering SWR if stale) or compute on cold miss."""
        rconn = self._get_async_client()
        key = build_cache_key(spec, args, kwargs, self.namespace)
        entry = _deserialize_entry(await rconn.get(key))

        if entry is not None:
            stale = entry.is_stale(spec.ttl)
            self._log_hit(spec.func.__qualname__, key, stale=stale)
            if stale:
                self._schedule_async_refresh(spec, compute_fn, key, args, kwargs)
            return entry.data

        return await self._acompute_with_lock(spec, compute_fn, key, args, kwargs)

    async def _acompute_with_lock(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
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
                    existing = _deserialize_entry(await rconn.get(key))
                    if existing is not None:
                        return existing.data
                    result = await self._acall(compute_fn, args, kwargs)
                    encoded = _to_jsonable(result)
                    await self._aset_entry(key, encoded)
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

            existing = _deserialize_entry(await rconn.get(key))
            if existing is not None:
                return existing.data

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _schedule_async_refresh(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        staleness_ttl: Optional[float] = None,
    ) -> None:
        if key in self._async_refreshing:
            return
        self._async_refreshing.add(key)
        effective_ttl = spec.ttl if staleness_ttl is None else staleness_ttl
        task = asyncio.create_task(
            self._arun_background_refresh(
                spec, compute_fn, key, args, kwargs, effective_ttl
            )
        )
        self._track_task(task)

    async def _arun_background_refresh(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        effective_ttl: Optional[float],
    ) -> None:
        rconn = self._get_async_client()
        lock_key = f"{key}:lock"
        lock_px = max(1, int(spec.lock_timeout * 1000))
        token = secrets.token_hex(16)
        try:
            acquired = await rconn.set(lock_key, token, nx=True, px=lock_px)
            if not acquired:
                return
            try:
                existing = _deserialize_entry(await rconn.get(key))
                if existing is not None and not existing.is_stale(effective_ttl):
                    return
                result = await self._acall(compute_fn, args, kwargs)
                await self._aset_entry(key, _to_jsonable(result))
            finally:
                await self._arelease_lock(lock_key, token)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log_error(
                f"Background refresh failed for {spec.func.__qualname__} ({key}): {exc}"
            )
        finally:
            self._async_refreshing.discard(key)

    async def arecompute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Immediately execute ``compute_fn`` and overwrite the cached value."""
        key = build_cache_key(spec, args, kwargs, self.namespace)
        result = await self._acall(compute_fn, args, kwargs)
        encoded = _to_jsonable(result)
        await self._aset_entry(key, encoded)
        return encoded

    # ------------------------------------------------------------------
    # Sync execution path (direct calls to sync functions & recompute)
    # ------------------------------------------------------------------

    def _set_entry(self, key: str, data: Any) -> None:
        rconn = self._get_sync_client()
        rconn.set(key, _serialize_entry(data, time.time()))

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
        """Synchronous counterpart to ``aget_or_compute`` for direct sync calls."""
        rconn = self._get_sync_client()
        key = build_cache_key(spec, args, kwargs, self.namespace)
        entry = _deserialize_entry(rconn.get(key))

        if entry is not None:
            stale = entry.is_stale(spec.ttl)
            self._log_hit(spec.func.__qualname__, key, stale=stale)
            if stale:
                self._schedule_sync_refresh(spec, compute_fn, key, args, kwargs)
            return entry.data

        return self._compute_with_lock(spec, compute_fn, key, args, kwargs)

    def _compute_with_lock(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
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
                    existing = _deserialize_entry(rconn.get(key))
                    if existing is not None:
                        return existing.data
                    result = compute_fn(*args, **kwargs)
                    encoded = _to_jsonable(result)
                    self._set_entry(key, encoded)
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

            existing = _deserialize_entry(rconn.get(key))
            if existing is not None:
                return existing.data

    def _schedule_sync_refresh(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        with self._sync_lock:
            if key in self._sync_refreshing:
                return
            self._sync_refreshing.add(key)

        thread = threading.Thread(
            target=self._run_sync_background_refresh,
            args=(spec, compute_fn, key, args, kwargs),
            daemon=True,
        )
        thread.start()

    def _run_sync_background_refresh(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        key: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        rconn = self._get_sync_client()
        lock_key = f"{key}:lock"
        lock_px = max(1, int(spec.lock_timeout * 1000))
        token = secrets.token_hex(16)
        try:
            acquired = rconn.set(lock_key, token, nx=True, px=lock_px)
            if not acquired:
                return
            try:
                existing = _deserialize_entry(rconn.get(key))
                if existing is not None and not existing.is_stale(spec.ttl):
                    return
                result = compute_fn(*args, **kwargs)
                self._set_entry(key, _to_jsonable(result))
            finally:
                self._release_lock(lock_key, token)
        except Exception as exc:
            self._log_error(
                f"Background refresh failed for {spec.func.__qualname__} ({key}): {exc}"
            )
        finally:
            with self._sync_lock:
                self._sync_refreshing.discard(key)

    def recompute(
        self,
        spec: CacheSpec,
        compute_fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Synchronously execute ``compute_fn`` and overwrite the cached value."""
        key = build_cache_key(spec, args, kwargs, self.namespace)
        result = compute_fn(*args, **kwargs)
        encoded = _to_jsonable(result)
        self._set_entry(key, encoded)
        return encoded

    # ------------------------------------------------------------------
    # Endpoint wrapping, pre-computation, and periodic refresh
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

    def schedule_refresh(
        self,
        func: Callable[..., Any],
        *args: Any,
        interval: Optional[float] = None,
        **kwargs: Any,
    ) -> str:
        """Register a ``@ep.cache`` function + arguments for periodic refresh.

        Returns the Redis cache key registered for periodic refresh.
        """
        spec = _require_cache_spec(func)
        refresh_interval = spec.ttl if interval is None else interval
        if refresh_interval is None or refresh_interval <= 0:
            raise ValueError(
                "Periodic refresh requires a positive ttl on @ep.cache "
                "or an explicit positive interval"
            )
        cache_key = build_cache_key(spec, args, kwargs, self.namespace)
        compute_fn = self._resolve_compute_fn(spec)
        self._refresh_targets[cache_key] = _RefreshTarget(
            spec=spec,
            compute_fn=compute_fn,
            args=args,
            kwargs=dict(kwargs),
            cache_key=cache_key,
            interval=float(refresh_interval),
        )
        if self._periodic_wakeup is not None:
            self._periodic_wakeup.set()
        return cache_key

    async def precompute(
        self,
        func: Callable[..., Any],
        *args: Any,
        force: bool = False,
        periodic: bool = False,
        interval: Optional[float] = None,
        **kwargs: Any,
    ) -> Any:
        """Explicitly pre-compute and populate cache for ``func(*args, **kwargs)``.

        Intended to be called from application startup (e.g. FastAPI ``lifespan``).
        When ``force=False`` (default), skips recomputation if a fresh value is
        already present in Redis (safe across multi-worker startups).
        When ``periodic=True``, also registers this target with the periodic
        background refresher.
        """
        spec = _require_cache_spec(func)
        if periodic:
            refresh_interval = spec.ttl if interval is None else interval
            if refresh_interval is None or refresh_interval <= 0:
                raise ValueError(
                    "Periodic refresh requires a positive ttl on @ep.cache "
                    "or an explicit positive interval"
                )
        compute_fn = self._resolve_compute_fn(spec)
        key = build_cache_key(spec, args, kwargs, self.namespace)

        if force:
            result = await self.arecompute(spec, compute_fn, args, kwargs)
        else:
            rconn = self._get_async_client()
            existing = _deserialize_entry(await rconn.get(key))
            if existing is not None:
                effective_ttl = spec.ttl if interval is None else interval
                if not existing.is_stale(effective_ttl):
                    result = existing.data
                else:
                    await self._arun_background_refresh(
                        spec, compute_fn, key, args, kwargs, effective_ttl
                    )
                    refreshed = _deserialize_entry(await rconn.get(key))
                    result = refreshed.data if refreshed is not None else existing.data
            else:
                result = await self._acompute_with_lock(
                    spec, compute_fn, key, args, kwargs
                )

        if periodic:
            self.schedule_refresh(func, *args, interval=interval, **kwargs)

        return result

    def start_periodic_refresh(self) -> None:
        """Start the background periodic refresh loop on the running event loop."""
        if self._periodic_task is not None and not self._periodic_task.done():
            return
        self._periodic_wakeup = asyncio.Event()
        self._periodic_stop = asyncio.Event()
        self._periodic_task = asyncio.create_task(self._periodic_loop())

    async def stop_periodic_refresh(self) -> None:
        """Stop the periodic refresh loop and await its exit."""
        if self._periodic_stop is not None:
            self._periodic_stop.set()
        if self._periodic_wakeup is not None:
            self._periodic_wakeup.set()
        if self._periodic_task is not None:
            if not self._periodic_task.done():
                self._periodic_task.cancel()
                try:
                    await self._periodic_task
                except asyncio.CancelledError:
                    pass
            self._periodic_task = None
        self._periodic_wakeup = None
        self._periodic_stop = None

    async def _periodic_loop(self) -> None:
        assert self._periodic_wakeup is not None
        assert self._periodic_stop is not None
        next_run: dict[str, float] = {}

        while not self._periodic_stop.is_set():
            now = time.monotonic()
            # Drop removed targets and initialize newly added targets
            for key in list(next_run):
                if key not in self._refresh_targets:
                    next_run.pop(key, None)
            for key, target in self._refresh_targets.items():
                if key not in next_run:
                    next_run[key] = now + target.interval

            if not self._refresh_targets:
                self._periodic_wakeup.clear()
                await self._periodic_wakeup.wait()
                continue

            soonest = min(next_run.values())
            delay = soonest - time.monotonic()
            if delay > 0:
                self._periodic_wakeup.clear()
                try:
                    await asyncio.wait_for(self._periodic_wakeup.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                continue

            now = time.monotonic()
            for key, target in list(self._refresh_targets.items()):
                due_at = next_run.get(key)
                if due_at is not None and now >= due_at:
                    next_run[key] = now + target.interval
                    self._schedule_async_refresh(
                        target.spec,
                        target.compute_fn,
                        target.cache_key,
                        target.args,
                        target.kwargs,
                        staleness_ttl=target.interval * 0.95,
                    )

    async def wait_for_background_tasks(self) -> None:
        """Await any currently running background refresh tasks."""
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)

    async def close(self) -> None:
        """Stop background refresh tasks and close owned Redis connections."""
        await self.stop_periodic_refresh()

        if self._background_tasks:
            tasks = list(self._background_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._background_tasks.clear()

        if self._owns_async_client and self._async_client is not None:
            await self._async_client.aclose()
            self._async_client = None
            self._owns_async_client = False

        if self._owns_sync_client and self._sync_client is not None:
            self._sync_client.close()
            self._sync_client = None
            self._owns_sync_client = False

    @asynccontextmanager
    async def lifespan(self):
        """Async context manager for FastAPI lifespan integration."""
        self.start_periodic_refresh()
        try:
            yield self
        finally:
            await self.close()


# ----------------------------------------------------------------------
# Default module-level cache registry (used by @ep.cache & recompute())
# ----------------------------------------------------------------------

_default_cache: Optional[APICache] = None


def configure_api_cache(
    redis_conn: Any,
    *,
    debug: bool = False,
    logger: Optional[logging.Logger] = None,
    namespace: str = DEFAULT_KEY_PREFIX,
) -> APICache:
    """Configure and return the shared default ``APICache`` instance."""
    global _default_cache
    _default_cache = APICache(
        redis_conn,
        debug=debug,
        logger=logger,
        namespace=namespace,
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


def reset_api_cache() -> None:
    """Clear the default ``APICache`` instance (primarily for testing)."""
    global _default_cache
    _default_cache = None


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
    key_prefix: Optional[str] = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
) -> Callable[..., Any]:
    """Create a cached wrapper with ``.recompute()`` attached for ``@ep.cache``."""
    spec = CacheSpec(
        func=func,
        ttl=ttl,
        key_prefix=key_prefix,
        lock_timeout=lock_timeout,
        wait_timeout=wait_timeout,
    )

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            return await get_api_cache().aget_or_compute(spec, func, args, kwargs)

        async def async_recompute(*args: Any, **kwargs: Any) -> Any:
            return await get_api_cache().arecompute(spec, func, args, kwargs)

        async_wrapper._api_cache_spec = spec  # type: ignore[attr-defined]
        async_wrapper.recompute = async_recompute  # type: ignore[attr-defined]
        return async_wrapper

    @wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        return get_api_cache().get_or_compute(spec, func, args, kwargs)

    def sync_recompute(*args: Any, **kwargs: Any) -> Any:
        return get_api_cache().recompute(spec, func, args, kwargs)

    sync_wrapper._api_cache_spec = spec  # type: ignore[attr-defined]
    sync_wrapper.recompute = sync_recompute  # type: ignore[attr-defined]
    return sync_wrapper
