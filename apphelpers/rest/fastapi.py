import inspect
from functools import wraps
from typing import Annotated

from converge import settings
from fastapi import APIRouter, Body, Depends, File, Form, Header, Query
from fastapi.encoders import jsonable_encoder
from fastapi.routing import APIRoute
from starlette.requests import Request

from apphelpers.async_sessions import SessionDBHandler
from apphelpers.db import (
    async_dbtransaction_ctx,
    dbtransaction_ctx,
    peewee_enabled,
    AsyncPostgresqlDatabase,
)
from apphelpers.errors.fastapi import (
    BaseError,
    HTTP401Unauthorized,
    HTTP403Forbidden,
    HTTP404NotFound,
    InvalidSessionError,
)
from apphelpers.rest import endpoint as ep
from apphelpers.rest.cache import (
    DEFAULT_KEY_PREFIX,
    configure_api_cache,
    get_api_cache,
)
from apphelpers.rest.common import User, notify_honeybadger, phony

if settings.get("HONEYBADGER_API_KEY"):
    from honeybadger import Honeybadger


def raise_not_found_on_none(f, enabled=None):
    should_raise = (
        getattr(f, "not_found_on_none", None) is True if enabled is None else enabled
    )
    if should_raise:
        if inspect.iscoroutinefunction(f):

            @wraps(f)
            async def async_wrapper(*ar, **kw):
                ret = await f(*ar, **kw)
                if ret is None:
                    raise HTTP404NotFound()
                return ret

            return async_wrapper
        else:

            @wraps(f)
            def wrapper(*ar, **kw):
                ret = f(*ar, **kw)
                if ret is None:
                    raise HTTP404NotFound()
                return ret

            return wrapper
    return f


def response_model_encoder(f, method_kw):
    """Serialize ``f``'s result like FastAPI's response_model options would.

    Used for cached endpoints: the cached JSON must keep ``exclude_unset`` and
    similar semantics, otherwise model fields the handler never set would be
    returned (as defaults) once the response is served from cache.
    """
    options = dict(
        by_alias=method_kw.get("response_model_by_alias", True),
        exclude_unset=method_kw.get("response_model_exclude_unset", False),
        exclude_defaults=method_kw.get("response_model_exclude_defaults", False),
        exclude_none=method_kw.get("response_model_exclude_none", False),
    )
    if inspect.iscoroutinefunction(f):

        @wraps(f)
        async def async_wrapper(*ar, **kw):
            return jsonable_encoder(await f(*ar, **kw), **options)

        return async_wrapper

    @wraps(f)
    def wrapper(*ar, **kw):
        return jsonable_encoder(f(*ar, **kw), **options)

    return wrapper


def honeybadger_wrapper(hb):
    """
    wrapper that executes the function in a try/except
    If an exception occurs, it is first reported to Honeybadger
    """

    def wrapper(f):
        if inspect.iscoroutinefunction(f):

            @wraps(f)
            async def async_f_wrapped(*args, **kw):
                err_to_report = None
                try:
                    return await f(*args, **kw)
                except BaseError as e:
                    if e.report:
                        err_to_report = e
                    raise e
                except Exception as e:
                    err_to_report = e
                    raise e
                finally:
                    if err_to_report:
                        notify_honeybadger(
                            honeybadger=hb,
                            error=err_to_report,
                            func=f,
                            args=args,
                            kwargs=kw,
                        )

            return async_f_wrapped

        else:

            @wraps(f)
            def f_wrapped(*args, **kw):
                err_to_report = None
                try:
                    return f(*args, **kw)
                except BaseError as e:
                    if e.report:
                        err_to_report = e
                    raise e
                except Exception as e:
                    err_to_report = e
                    raise e

                finally:
                    if err_to_report:
                        notify_honeybadger(
                            honeybadger=hb,
                            error=err_to_report,
                            func=f,
                            args=args,
                            kwargs=kw,
                        )

            return f_wrapped

    return wrapper


if peewee_enabled:

    def dbtransaction(db):
        """
        wrapper that make db transactions automic
        note db connections are used only when it is needed (hence there is no
        usual connection open/close)
        """

        def wrapper(f):
            if inspect.iscoroutinefunction(f):

                @wraps(f)
                async def async_wrapper(*ar, **kw):
                    with dbtransaction_ctx(db):
                        return await f(*ar, **kw)

                return async_wrapper
            else:

                @wraps(f)
                async def sync_wrapper(*ar, **kw):
                    with dbtransaction_ctx(db):
                        return f(*ar, **kw)

                return sync_wrapper

        return wrapper

    def async_dbtransaction(db):
        """
        wrapper that make db transactions automic
        note db connections are used only when it is needed (hence there is no
        usual connection open/close)
        """

        def wrapper(f):
            if inspect.iscoroutinefunction(f):

                @wraps(f)
                async def async_wrapper(*ar, **kw):
                    async with async_dbtransaction_ctx(db):
                        return await f(*ar, **kw)

                return async_wrapper
            else:

                @wraps(f)
                async def sync_wrapper(*ar, **kw):
                    async with async_dbtransaction_ctx(db):
                        # Run sync peewee code in a greenlet so its queries
                        # bridge to the async connection via await_()
                        return await db.run(f, *ar, **kw)

                return sync_wrapper

        return wrapper

else:
    # for piccolo db
    def dbtransaction(engine, allow_nested=True):
        async def dependency():
            async with dbtransaction_ctx(engine, allow_nested=allow_nested):
                yield

        return Depends(dependency)

    def _piccolo_dbtransaction_wrapper(engine, allow_nested=True):
        def wrapper(f):
            if inspect.iscoroutinefunction(f):

                @wraps(f)
                async def async_wrapper(*ar, **kw):
                    async with dbtransaction_ctx(engine, allow_nested=allow_nested):
                        return await f(*ar, **kw)

                return async_wrapper

            @wraps(f)
            async def sync_wrapper(*ar, **kw):
                async with dbtransaction_ctx(engine, allow_nested=allow_nested):
                    return f(*ar, **kw)

            return sync_wrapper

        return wrapper


async def get_current_user(request: Request):
    return request.state.user if request.state.user.id else None


async def get_current_user_id(request: Request):
    return request.state.user.id


async def get_current_user_name(request: Request):
    return request.state.user.name


async def get_current_user_email(request: Request):
    return request.state.user.email


async def get_current_user_mobile(request: Request):
    return request.state.user.mobile


async def get_current_domain(request: Request):
    return request.headers["HOST"]


async def get_json_body(request: Request):
    return (
        await request.json()
        if request.headers.get("content-type") == "application/json"
        else {}
    )


async def get_raw_body(request: Request):
    return await request.body()


async def get_user_agent(request: Request):
    return request.headers.get("USER-AGENT", "")


async def get_user_ip(request: Request):
    return request.headers["X-FORWARDED-FOR"]


raw_body = Annotated[bytes, Depends(get_raw_body)]
json_body = Annotated[dict, Depends(get_json_body)]


class RequestHeaders:
    user_agent = Annotated[str, Depends(get_user_agent)]
    user_ip = Annotated[str, Depends(get_user_ip)]
    domain = Annotated[str, Depends(get_current_domain)]
    custom = Annotated[str, Header()]


class AuthParams:
    user = Annotated[User, Depends(get_current_user)]
    user_id = Annotated[int, Depends(get_current_user_id)]
    user_name = Annotated[str, Depends(get_current_user_name)]
    user_email = Annotated[str, Depends(get_current_user_email)]
    user_mobile = Annotated[str, Depends(get_current_user_mobile)]


class QueryParams:
    list_of_str = Annotated[list[str], Query()]
    list_of_int = Annotated[list[int], Query()]


class BodyParams:
    str = Annotated[str | None, Body(embed=True)]
    int = Annotated[int | None, Body(embed=True)]
    file = Annotated[bytes | None, File()]
    float = Annotated[float | None, Body(embed=True)]
    bool = Annotated[bool | None, Body(embed=True)]
    dict = Annotated[dict | None, Body(embed=True)]
    bytes = Annotated[bytes | None, Body(embed=True)]
    list_of_str = Annotated[list[str] | None, Body(embed=True)]
    list_of_int = Annotated[list[int] | None, Body(embed=True)]
    list_of_float = Annotated[list[float] | None, Body(embed=True)]
    list_of_bool = Annotated[list[bool] | None, Body(embed=True)]
    list_of_dict = Annotated[list[dict] | None, Body(embed=True)]


class FormParams:
    str = Annotated[str, Form()]
    int = Annotated[int, Form()]
    file = Annotated[bytes, File()]
    float = Annotated[float, Form()]
    bool = Annotated[bool, Form()]
    bytes = Annotated[bytes, Form()]


class AuthByHeaderRouter(APIRoute):
    sessions = None
    auth_header_name = None

    @classmethod
    def setup_sessions(cls, sessions: SessionDBHandler):
        cls.sessions = sessions

    @classmethod
    def set_auth_header_name(cls, name: str):
        cls.auth_header_name = name

    def extract_auth_token(self, _request: Request):
        return _request.headers.get(self.auth_header_name)

    def get_route_handler(self):
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(_request: Request):
            uid, groups, name, email, mobile, site_groups, site_ctx = (
                None,
                [],
                "",
                None,
                None,
                {},
                None,
            )

            token = self.extract_auth_token(_request)
            if token:
                session = await self.sessions.get(  # type: ignore
                    token,
                    [
                        "uid",
                        "name",
                        "groups",
                        "email",
                        "mobile",
                        "site_groups",
                        "site_ctx",
                    ],
                )
                uid, name, groups, email, mobile, site_groups, site_ctx = (
                    session["uid"],
                    session["name"],
                    session["groups"],
                    session["email"],
                    session["mobile"],
                    session["site_groups"],
                    session["site_ctx"],
                )

            _request.state.user = User(
                sid=token,
                id=uid,
                name=name,
                groups=groups,
                email=email,
                mobile=mobile,
                site_groups=site_groups,
                site_ctx=site_ctx,
            )

            return await original_route_handler(_request)

        original_route_handler.__signature__ = inspect.signature(
            original_route_handler
        ).replace(
            parameters=[
                # Use all parameters from handler
                *inspect.signature(original_route_handler).parameters.values(),
                inspect.Parameter(
                    name="_request",
                    kind=inspect.Parameter.VAR_POSITIONAL,
                    annotation=Request,
                ),
            ],
        )
        return custom_route_handler


class AuthByCookieOrHeaderRouter(AuthByHeaderRouter):
    auth_cookie_name = None

    @classmethod
    def set_auth_cookie_name(cls, cookie_name: str):
        cls.auth_cookie_name = cookie_name

    def extract_auth_token(self, _request: Request):
        return _request.cookies.get(self.auth_cookie_name) or _request.headers.get(
            self.auth_header_name
        )


class OptionalAuthByHeaderRouter(AuthByHeaderRouter):
    def get_route_handler(self):
        original_route_handler = super(AuthByHeaderRouter, self).get_route_handler()

        async def custom_route_handler(_request: Request):
            uid, groups, name, email, mobile, site_groups, site_ctx = (
                None,
                [],
                "",
                None,
                None,
                {},
                None,
            )

            token = self.extract_auth_token(_request)
            if token:
                try:
                    session = await self.sessions.get(  # type: ignore
                        token,
                        [
                            "uid",
                            "name",
                            "groups",
                            "email",
                            "mobile",
                            "site_groups",
                            "site_ctx",
                        ],
                    )
                    uid, name, groups, email, mobile, site_groups, site_ctx = (
                        session["uid"],
                        session["name"],
                        session["groups"],
                        session["email"],
                        session["mobile"],
                        session["site_groups"],
                        session["site_ctx"],
                    )
                except InvalidSessionError:
                    pass

            _request.state.user = User(
                sid=token,
                id=uid,
                name=name,
                groups=groups,
                email=email,
                mobile=mobile,
                site_groups=site_groups,
                site_ctx=site_ctx,
            )
            return await original_route_handler(_request)

        original_route_handler.__signature__ = inspect.signature(
            original_route_handler
        ).replace(
            parameters=[
                # Use all parameters from handler
                *inspect.signature(original_route_handler).parameters.values(),
                inspect.Parameter(
                    name="_request",
                    kind=inspect.Parameter.VAR_POSITIONAL,
                    annotation=Request,
                ),
            ],
        )
        return custom_route_handler


class OptionalAuthByCookieOrHeaderRouter(OptionalAuthByHeaderRouter):
    auth_cookie_name = None

    @classmethod
    def set_auth_cookie_name(cls, cookie_name: str):
        cls.auth_cookie_name = cookie_name

    def extract_auth_token(self, _request: Request):
        return _request.cookies.get(self.auth_cookie_name) or _request.headers.get(
            self.auth_header_name
        )


class APIFactory:
    def __init__(
        self,
        sessiondb_conn=None,
        urls_prefix="",
        site_identifier=None,
        auth_header_name="Authorization",
        auth_cookie_name="__s",
        cache_conn=None,
    ):
        self.access_wrapper = phony
        self.multi_site_enabled = False
        self.site_identifier = site_identifier
        self.urls_prefix = urls_prefix.rstrip("/")
        self.db_tr_wrapper = phony
        self._piccolo_tr_wrapper = phony
        self.honeybadger_wrapper = phony
        self.api_cache = None

        self.sessions = None
        self.sessiondb_conn = sessiondb_conn
        if site_identifier:
            self.enable_multi_site(site_identifier)
        if sessiondb_conn:
            self.setup_session_db(sessiondb_conn)
        if cache_conn is not None:
            self.setup_cache(cache_conn)

        self.unsecure_router = APIRouter()
        self.auth_by_header_router = APIRouter(route_class=AuthByHeaderRouter)
        self.auth_by_cookie_or_header_router = APIRouter(
            route_class=AuthByCookieOrHeaderRouter
        )
        self.optional_auth_by_header_router = APIRouter(
            route_class=OptionalAuthByHeaderRouter
        )
        self.optional_auth_by_cookie_or_header_router = APIRouter(
            route_class=OptionalAuthByCookieOrHeaderRouter
        )

        # For piccolo, dbtransaction is handled as dependency, we need separate
        # routers with dbtransaction dependency if setup_db_transaction is called
        self.unsecure_router_with_dbtransaction = None
        self.auth_by_header_router_with_dbtransaction = None
        self.auth_by_cookie_or_header_router_with_dbtransaction = None
        self.optional_auth_by_header_router_with_dbtransaction = None
        self.optional_auth_by_cookie_or_header_router_with_dbtransaction = None

        self.setup_auth_header(auth_header_name)
        self.setup_auth_cookie(auth_cookie_name)

    def list_routers(self) -> list[APIRouter]:
        # NOTE Here order of router inclusion is important.
        # The secure router should be included before the router.
        return [
            router
            for router in (
                self.auth_by_header_router,
                self.auth_by_header_router_with_dbtransaction,
                self.auth_by_cookie_or_header_router,
                self.auth_by_cookie_or_header_router_with_dbtransaction,
                self.optional_auth_by_header_router,
                self.optional_auth_by_header_router_with_dbtransaction,
                self.optional_auth_by_cookie_or_header_router,
                self.optional_auth_by_cookie_or_header_router_with_dbtransaction,
                self.unsecure_router,
                self.unsecure_router_with_dbtransaction,
            )
            if router is not None
        ]

    def enable_multi_site(self, site_identifier: str):
        self.multi_site_enabled = True
        self.site_identifier = site_identifier
        if self.sessions:
            # if sessions are already set up, we need to reconfigure them
            self.setup_session_db(self.sessiondb_conn)

    def setup_db_transaction(self, db):
        if peewee_enabled:
            if isinstance(db, AsyncPostgresqlDatabase):
                self.db_tr_wrapper = async_dbtransaction(db)
            else:
                self.db_tr_wrapper = dbtransaction(db)

        else:
            # For piccolo, dbtransaction is handled as dependency,
            # we need separate routers with dbtransaction dependency
            self._piccolo_tr_wrapper = _piccolo_dbtransaction_wrapper(db)
            self.unsecure_router_with_dbtransaction = APIRouter(
                dependencies=[dbtransaction(db)]
            )
            self.auth_by_header_router_with_dbtransaction = APIRouter(
                route_class=AuthByHeaderRouter, dependencies=[dbtransaction(db)]
            )
            self.auth_by_cookie_or_header_router_with_dbtransaction = APIRouter(
                route_class=AuthByCookieOrHeaderRouter,
                dependencies=[dbtransaction(db)],
            )
            self.optional_auth_by_header_router_with_dbtransaction = APIRouter(
                route_class=OptionalAuthByHeaderRouter, dependencies=[dbtransaction(db)]
            )
            self.optional_auth_by_cookie_or_header_router_with_dbtransaction = (
                APIRouter(
                    route_class=OptionalAuthByCookieOrHeaderRouter,
                    dependencies=[dbtransaction(db)],
                )
            )

    def setup_honeybadger_monitoring(self):
        api_key = settings.HONEYBADGER_API_KEY
        if not api_key:
            print("Info: Honeybadger API KEY not found. Honeybadger not set")
            return

        print("Info: Setting up Honeybadger")
        hb = Honeybadger()
        hb.configure(api_key=api_key)
        self.honeybadger_wrapper = honeybadger_wrapper(hb)

    def setup_cache(
        self,
        cache_conn,
        *,
        debug=None,
        logger=None,
        namespace=DEFAULT_KEY_PREFIX,
        db_wrapper=None,
    ):
        """Configure Redis-backed API response caching for ``@ep.cache`` endpoints."""
        if debug is None:
            debug = bool(settings.get("DEBUG", False))
        if logger is None:
            from apphelpers.loggers import app_logger

            logger = app_logger
        self.api_cache = configure_api_cache(
            cache_conn,
            debug=debug,
            logger=logger,
            namespace=namespace,
            db_wrapper=db_wrapper,
        )
        return self.api_cache

    def _require_api_cache(self):
        # Fall back to the process-wide cache so a Celery worker that calls
        # configure_api_cache(...) can import endpoint modules without setup_cache.
        return self.api_cache if self.api_cache is not None else get_api_cache()

    def setup_auth_header(self, auth_header_name: str):
        AuthByHeaderRouter.set_auth_header_name(auth_header_name)
        AuthByCookieOrHeaderRouter.set_auth_header_name(auth_header_name)
        OptionalAuthByHeaderRouter.set_auth_header_name(auth_header_name)
        OptionalAuthByCookieOrHeaderRouter.set_auth_header_name(auth_header_name)

    def setup_auth_cookie(self, auth_cookie_name: str):
        AuthByCookieOrHeaderRouter.set_auth_cookie_name(auth_cookie_name)
        OptionalAuthByCookieOrHeaderRouter.set_auth_cookie_name(auth_cookie_name)

    def setup_session_db(self, sessiondb_conn):
        """
        redis_conn_params: dict() with below keys
                           (host, port, password, db)
        """
        self.sessions = SessionDBHandler(sessiondb_conn)
        OptionalAuthByHeaderRouter.setup_sessions(self.sessions)
        OptionalAuthByCookieOrHeaderRouter.setup_sessions(self.sessions)
        AuthByHeaderRouter.setup_sessions(self.sessions)
        AuthByCookieOrHeaderRouter.setup_sessions(self.sessions)

        def access_wrapper(f):
            """
            This is the authentication + authorization part
            """
            login_required = getattr(f, "login_required", None)
            any_group_required = getattr(f, "any_group_required", None)
            all_groups_required = getattr(f, "all_groups_required", None)
            groups_forbidden = getattr(f, "groups_forbidden", None)
            authorizer = getattr(f, "authorizer", None)

            if login_required:

                @wraps(f)
                async def wrapper(_request, *args, **kw):
                    user = _request.state.user

                    # this is authentication part
                    if not user.id:
                        raise HTTP401Unauthorized("Invalid or expired session")

                    # this is authorization part
                    groups = set(user.groups)

                    if any_group_required and groups.isdisjoint(any_group_required):
                        raise HTTP403Forbidden("Unauthorized access")

                    if all_groups_required and not groups.issuperset(
                        all_groups_required
                    ):
                        raise HTTP403Forbidden("Unauthorized access")

                    if groups_forbidden and groups.intersection(groups_forbidden):
                        raise HTTP403Forbidden("Unauthorized access")

                    if authorizer and not authorizer(user, *args, **kw):
                        raise HTTP403Forbidden("Unauthorized access")

                    return (
                        await f(*args, **kw)
                        if inspect.iscoroutinefunction(f)
                        else f(*args, **kw)
                    )

                f.__signature__ = inspect.signature(f).replace(
                    parameters=[
                        # Use all parameters from handler
                        *inspect.signature(f).parameters.values(),
                        inspect.Parameter(
                            name="_request",
                            kind=inspect.Parameter.VAR_POSITIONAL,
                            annotation=Request,
                        ),
                    ],
                )
            else:
                wrapper = f

            return wrapper

        def multisite_access_wrapper(f):
            """
            This is the authentication + authorization part
            """
            login_required = getattr(f, "login_required", False)
            any_group_required = getattr(f, "any_group_required", False)
            all_groups_required = getattr(f, "all_groups_required", False)
            groups_forbidden = getattr(f, "groups_forbidden", False)
            authorizer = getattr(f, "authorizer", False)

            if login_required:

                @wraps(f)
                async def wrapper(_request, *args, **kw):
                    user: User = _request.state.user
                    site_id = (
                        int(kw[self.site_identifier])
                        if kw.get(self.site_identifier) is not None
                        else None
                    )

                    # this is authentication part
                    if not user.id:
                        raise HTTP401Unauthorized("Invalid or expired session")

                    # bound site authorization
                    if (
                        user.site_ctx
                        and site_id != user.site_ctx
                        and getattr(f, "ignore_site_ctx", False) is False
                    ):
                        raise HTTP401Unauthorized("Invalid or expired session")

                    # this is authorization part
                    groups = set(user.groups)
                    if site_id:
                        groups = groups.union(user.site_groups.get(site_id, []))

                    if any_group_required and groups.isdisjoint(any_group_required):
                        raise HTTP403Forbidden("Unauthorized access")

                    if all_groups_required and not groups.issuperset(
                        all_groups_required
                    ):
                        raise HTTP403Forbidden("Unauthorized access")

                    if groups_forbidden and groups.intersection(groups_forbidden):
                        raise HTTP403Forbidden("Unauthorized access")

                    if authorizer and not authorizer(user, *args, **kw):
                        raise HTTP403Forbidden("Unauthorized access")

                    return (
                        await f(*args, **kw)
                        if inspect.iscoroutinefunction(f)
                        else f(*args, **kw)
                    )

                f.__signature__ = inspect.signature(f).replace(
                    parameters=[
                        # Use all parameters from handler
                        *inspect.signature(f).parameters.values(),
                        inspect.Parameter(
                            name="_request",
                            kind=inspect.Parameter.VAR_POSITIONAL,
                            annotation=Request,
                        ),
                    ],
                )
            else:
                wrapper = f

            return wrapper

        self.access_wrapper = (
            multisite_access_wrapper if self.multi_site_enabled else access_wrapper
        )

    def choose_router(self, f):
        if (
            peewee_enabled
            or getattr(f, "skip_dbtransaction", False)
            or hasattr(f, "_api_cache_spec")
            or self.unsecure_router_with_dbtransaction is None
        ):
            if getattr(f, "auth_by_cookie_or_header", False):
                if getattr(f, "login_optional", False):
                    return self.optional_auth_by_cookie_or_header_router
                else:  # login_required
                    f.login_required = True
                    return self.auth_by_cookie_or_header_router

            elif getattr(f, "login_optional", False):
                return self.optional_auth_by_header_router

            elif getattr(f, "skip_authorization", False):
                return self.unsecure_router

            elif self.sessions:  # login_required
                f.login_required = True
                return self.auth_by_header_router

            else:  # sessions config not set up
                return self.unsecure_router

        # For piccolo, dbtransaction is handled by separate routers
        elif getattr(f, "auth_by_cookie_or_header", False):
            if getattr(f, "login_optional", False):
                return self.optional_auth_by_cookie_or_header_router_with_dbtransaction
            else:  # login_required
                f.login_required = True
                return self.auth_by_cookie_or_header_router_with_dbtransaction

        elif getattr(f, "login_optional", False):
            return self.optional_auth_by_header_router_with_dbtransaction

        elif getattr(f, "skip_authorization", False):
            return self.unsecure_router_with_dbtransaction

        elif self.sessions:  # login_required
            f.login_required = True
            return self.auth_by_header_router_with_dbtransaction

        else:  # sessions config not set up
            return self.unsecure_router_with_dbtransaction

    def build(self, method, method_args, method_kw, f):
        module = f.__module__.split(".")[-1].strip("_")
        name = f.__name__.strip("_")
        response_model = getattr(f, "response_model", None)
        db_tr_wrapper = (
            phony
            if peewee_enabled is False or getattr(f, "skip_dbtransaction", False)
            else self.db_tr_wrapper
        )

        if "operation_id" not in method_kw:
            method_kw["operation_id"] = f"{name}_{module}"
        if "name" not in method_kw:
            method_kw["name"] = method_kw["operation_id"]
        if "tags" not in method_kw:
            method_kw["tags"] = [module]

        if response_model is not None and "response_model" not in method_kw:
            method_kw["response_model"] = response_model

        if (
            "response_model" in method_kw
            and "response_model_exclude_unset" not in method_kw
        ):
            method_kw["response_model_exclude_unset"] = True

        print(
            f"{method_args[0]}",
            f"[{method.__name__.upper()}] => {f.__module__}:{f.__name__}",
        )
        m = method(*method_args, **method_kw)
        cache_spec = getattr(f, "_api_cache_spec", None)
        if cache_spec is not None:
            api_cache = self._require_api_cache()
            raw_f = cache_spec.func
            inner_db_wrapper = (
                phony
                if getattr(f, "skip_dbtransaction", False)
                else (
                    self.db_tr_wrapper if peewee_enabled else self._piccolo_tr_wrapper
                )
            )
            db_wrapped = inner_db_wrapper(raw_f)
            if "response_model" in method_kw:
                db_wrapped = response_model_encoder(db_wrapped, method_kw)
            api_cache.register_compute_fn(cache_spec, db_wrapped)
            not_found_enabled = getattr(f, "not_found_on_none", None) is True
            compute_fn = raise_not_found_on_none(db_wrapped, enabled=not_found_enabled)
            cached_f = api_cache.wrap_endpoint(cache_spec, compute_fn, outer_func=f)
            f = self.access_wrapper(self.honeybadger_wrapper(cached_f))
        else:
            f = self.access_wrapper(
                self.honeybadger_wrapper(raise_not_found_on_none(db_tr_wrapper(f)))
            )
        # NOTE: ^ wrapper ordering is important. access_wrapper needs request which
        # others don't. If access_wrapper comes late in the order it won't be passed
        # request parameter.
        return m(f)

    def get(self, path, *a, **k):
        def _wrapper(f):
            router = self.choose_router(f)
            full_path = (
                path if path.startswith("/") else f"{self.urls_prefix}/{path}"
            ).rstrip("/")
            args = (full_path,) + a
            return self.build(router.get, args, k, f)

        return _wrapper

    def post(self, path, *a, **k):
        def _wrapper(f):
            router = self.choose_router(f)
            full_path = (
                path if path.startswith("/") else f"{self.urls_prefix}/{path}"
            ).rstrip("/")
            args = (full_path,) + a
            return self.build(router.post, args, k, f)

        return _wrapper

    def put(self, path, *a, **k):
        def _wrapper(f):
            router = self.choose_router(f)
            full_path = (
                path if path.startswith("/") else f"{self.urls_prefix}/{path}"
            ).rstrip("/")
            args = (full_path,) + a
            return self.build(router.put, args, k, f)

        return _wrapper

    def patch(self, path, *a, **k):
        def _wrapper(f):
            router = self.choose_router(f)
            full_path = (
                path if path.startswith("/") else f"{self.urls_prefix}/{path}"
            ).rstrip("/")
            args = (full_path,) + a
            return self.build(router.patch, args, k, f)

        return _wrapper

    def delete(self, path, *a, **k):
        def _wrapper(f):
            router = self.choose_router(f)
            full_path = (
                path if path.startswith("/") else f"{self.urls_prefix}/{path}"
            ).rstrip("/")
            args = (full_path,) + a
            return self.build(router.delete, args, k, f)

        return _wrapper

    def map_resource(self, collection_url, resource=None, handlers=None, id_field="id"):
        if resource:
            raise NotImplementedError("Resource not supported yet")

        collection_url = collection_url.rstrip("/")
        resource_url = f"{collection_url}/{{{id_field}}}"
        assert isinstance(handlers, (list, tuple)), "handlers should be list or tuple"
        (
            get_collection,
            add_resource,
            replace_resource,
            get_resource,
            update_resource,
            delete_resource,
        ) = handlers

        if get_collection:
            self.get(collection_url)(get_collection)
        if add_resource:
            self.post(collection_url)(add_resource)
        if replace_resource:
            self.put(resource_url)(replace_resource)
        if get_resource:
            self.get(resource_url)(get_resource)
        if update_resource:
            self.patch(resource_url)(update_resource)
        if delete_resource:
            self.delete(resource_url)(delete_resource)


@ep.login_required
def whoami(user: User = AuthParams.user):
    return user.to_dict()
