from __future__ import annotations

from collections.abc import Iterable
from enum import Enum

from apphelpers.rest.cache import (
    DEFAULT_LOCK_TIMEOUT,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_WAIT_TIMEOUT,
    make_cached_callable,
)


def _unpack(objs):
    if isinstance(objs, Iterable) and not isinstance(objs, (str, bytes)):
        for obj in objs:
            yield from _unpack(obj)
    elif isinstance(objs, Enum):
        yield objs.value
    else:
        yield objs


def login_required(func):
    """Auth token is required for this endpoint."""

    func.login_required = True
    return func


def login_optional(func):
    """Auth token is optional for this endpoint."""

    func.login_optional = True
    return func


def skip_authorization(func):
    """Auth token is not required for this endpoint."""

    func.skip_authorization = True
    return func


def auth_by_cookie_or_header(func):
    """Auth token can be provided by cookie or header."""

    func.auth_by_cookie_or_header = True
    return func


def any_group_required(*groups):
    """Any of the mentioned groups is required."""

    def decorator(func):
        func.any_group_required = set(_unpack(groups))
        return login_required(func)

    return decorator


def all_groups_required(*groups):
    """All of the mentioned groups are required."""

    def decorator(func):
        func.all_groups_required = set(_unpack(groups))
        return login_required(func)

    return decorator


def groups_forbidden(*groups):
    """None of the mentioned groups are allowed."""

    def decorator(func):
        func.groups_forbidden = set(_unpack(groups))
        return login_required(func)

    return decorator


def authorizer(authorizer):
    """Custom the authorizer for this endpoint."""

    def decorator(func):
        func.authorizer = authorizer
        return login_required(func)

    return decorator


def ignore_site_ctx(func):
    """Ignore site context for this endpoint."""

    func.ignore_site_ctx = True
    return login_required(func)


def not_found_on_none(func):
    """If the return value is None, return HTTP 404 Not Found error."""

    func.not_found_on_none = True
    return func


def response_model(response_model):
    """[FastAPI only] Set response model for this endpoint."""

    def decorator(func):
        func.response_model = response_model
        return func

    return decorator


def skip_dbtransaction(func):
    """Skip database transaction for this endpoint."""

    func.skip_dbtransaction = True
    return func


def cache(
    ttl=None,
    *,
    idle_ttl=None,
    key_prefix=None,
    lock_timeout=DEFAULT_LOCK_TIMEOUT,
    wait_timeout=DEFAULT_WAIT_TIMEOUT,
    max_entries=DEFAULT_MAX_ENTRIES,
):
    """[FastAPI] Cache JSON-serializable API responses in Redis (never expiring).

    Supports ``@ep.cache``, ``@ep.cache(ttl=None)``, and ``@ep.cache(ttl=60)``.
    Parameters must be JSON-safe (int, float, str, bool, None, Enum, and
    list / dict[str, ...] / Optional of these); anything else raises ``TypeError``
    at decoration time. ``ttl=None`` on a function with parameters requires
    ``idle_ttl``. At most ``max_entries`` parameter combinations are cached per
    function (``None`` = unlimited); further combinations are served uncached.
    Cache is built lazily on first request. Attaches ``.recompute(*args, **kwargs)``,
    ``.stats(*args, **kwargs)``, and ``.delete(*args, **kwargs)`` on the decorated
    callable. Periodic rebuilds and zero-hit auto-deletion are driven by
    ``apphelpers.rest.cache.tick()`` (e.g. from a Celery Beat task).
    """
    if callable(ttl):
        return make_cached_callable(
            ttl,
            ttl=None,
            idle_ttl=idle_ttl,
            key_prefix=key_prefix,
            lock_timeout=lock_timeout,
            wait_timeout=wait_timeout,
            max_entries=max_entries,
        )

    def decorator(func):
        return make_cached_callable(
            func,
            ttl=ttl,
            idle_ttl=idle_ttl,
            key_prefix=key_prefix,
            lock_timeout=lock_timeout,
            wait_timeout=wait_timeout,
            max_entries=max_entries,
        )

    return decorator
