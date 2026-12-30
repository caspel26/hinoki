"""Application object. Declarative only: it opens no resources."""

from __future__ import annotations

import dataclasses
import inspect
import logging
import sys
from collections.abc import Iterator, MutableMapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, tzinfo
from functools import partial
from pathlib import Path
from types import FrameType, ModuleType
from typing import Any, Literal, NamedTuple, cast
from zoneinfo import ZoneInfo

from hinoki.api import API
from hinoki.cache import CacheModule
from hinoki.core import Router
from hinoki.db import DatabaseModule
from hinoki.dberrors import DbErrors, check_db_errors
from hinoki.docsui import brand as docs_brand_checks
from hinoki.docsui import check_llms_url
from hinoki.docsui import pages as docs_pages
from hinoki.errors import (
    ErrorContract,
    ErrorFormatter,
    ErrorRegistrar,
    ErrorRegistry,
    InputAnswer,
    InputErrors,
    RegistrationError,
)
from hinoki.events import EventBus, Handlers
from hinoki.fields import UNSET, Unset
from hinoki.http.middleware import Middleware, check_middleware
from hinoki.http.static import Static
from hinoki.mail import EmailModule, TemplateBase
from hinoki.management import Command, _normalize_commands
from hinoki.modules import Module, order_modules
from hinoki.openapi import SPEC_VERSIONS, OpenAPIBuilder, documented
from hinoki.pagination import (
    DEFAULT_MAX_PAGE_SIZE,
    DEFAULT_PAGE_SIZE,
    CursorPagination,
    Pagination,
)
from hinoki.parsers import (
    DEFAULT_PARSERS,
    SOURCE_DEFAULTS,
    UPLOAD_PARSERS,
    MultiPartParser,
    Parser,
    check_parsers,
)
from hinoki.profiles import Profile, checked_profile
from hinoki.project import ProjectError, ProjectManifest, manifest_declaring
from hinoki.renderers import DEFAULT_RENDERERS, Renderer, check_renderers
from hinoki.routing import (
    ASSET_ATTR,
    KEEP_TRAILING_SLASH_ATTR,
    Found,
    Includable,
    MethodNotAllowed,
    Mount,
    Route,
    RouteGroup,
    check_flag,
    check_input_errors,
    check_query_coerce,
    declared_at,
    refuse_static_overlap,
    refuse_tail_paths,
    route_of,
)
from hinoki.rules import Phase, Project, RuleSet, failing, qualified
from hinoki.runtime.asgi import ASGIAdapter
from hinoki.runtime.binding import (
    Binding,
    accepts_source,
    bind,
    declared_source,
    declares_upload,
)
from hinoki.runtime.config import RuntimeConfig
from hinoki.runtime.lifespan import Hook
from hinoki.runtime.session import blocking_session
from hinoki.schemaconfig import Coerce
from hinoki.settings import (
    AdminSettings,
    AppSettings,
    CacheSettings,
    DatabaseSettings,
    DocsBrand,
    DocsSettings,
    EmailSettings,
    ResponseSettings,
    SecurityHeader,
    Settings,
)
from hinoki.tagmeta import TagMetadata, check_tag_metadata
from hinoki.ui.components import load_components
from hinoki.ui.page import PageRenderer
from hinoki.ui.templates import TemplateError, Templates, TemplatesDirectory
from hinoki.ui.theme_sources import ThemeChoice, choose
from hinoki.utils import Clock, _read_utc, utc_now, utc_today
from hinoki.waivers import EXPIRED, WaiverError, apply_waivers, read_waivers
from hinoki.websocket import WebSocketRoute, websocket_of


def check_startup_url(value: str | None) -> str | None:
    """Validate an opt-in, literal ASCII path for the startup probe."""
    if value is None:
        return None
    allowed = frozenset(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/-._~"
    )
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value == "/"
        or "//" in value
        or any(char not in allowed for char in value)
        or any(part in {".", ".."} for part in value.split("/")[1:])
    ):
        raise RegistrationError(
            "startup_url must be a literal ASCII path without query, fragment, "
            "parameters, escapes, or dot segments"
        )
    return value


log = logging.getLogger("hinoki")


def admin_of(item: object) -> object | None:
    """The admin an included item is, or exposes as ``admin``."""
    if callable(getattr(item, "bind_timezone", None)):
        return item
    exposed = getattr(item, "admin", None)
    # Any attribute can be named ``admin``; only an object that binds is one.
    return exposed if callable(getattr(exposed, "bind_timezone", None)) else None


def bind_app_timezone(
    item: object,
    timezone: tzinfo,
    settings: AdminSettings | None = None,
    env_prefix: str = "",
) -> None:
    """Bind the timezone and server secret of the app to an included admin,
    whether it is included as an object or as an API class."""
    admin = admin_of(item)
    bind_timezone = getattr(admin, "bind_timezone", None)
    if callable(bind_timezone):
        bind_timezone(timezone)
    bind_settings = getattr(admin, "bind_settings", None)
    if callable(bind_settings):
        bind_settings(settings, env_prefix)


def bind_templates(item: object, directory: TemplatesDirectory | None) -> None:
    """Give an included admin or page renderer the app's templates directory."""
    bind = getattr(item, "bind_app_templates", None)
    if directory is not None and callable(bind):
        bind(directory)


def bind_theme(item: object, theme: ThemeChoice | None, base: Path | None) -> None:
    """Give an included admin or page renderer ``[ui] theme`` and the
    directory a relative theme path is read from."""
    bind = getattr(item, "bind_theme", None)
    if callable(bind):
        bind(theme, base)


def bind_app_timezones(
    items: Sequence[object],
    timezone: tzinfo,
    settings: AdminSettings | None = None,
    env_prefix: str = "",
) -> None:
    """Bind integrations after the app has validated all routes."""
    for mounted in flatten(items):
        bind_app_timezone(mounted.item, timezone, settings, env_prefix)


def check_hooks(option: str, hooks: Sequence[Hook]) -> tuple[Hook, ...]:
    """Validate and freeze an explicit list or tuple of hook callables."""
    if not isinstance(hooks, (list, tuple)):
        raise RegistrationError(f"{option} takes a list of functions")
    frozen = tuple(hooks)
    for hook in frozen:
        if not callable(hook):
            raise RegistrationError(f"{option}: {hook!r} is not a function")
        target = hook
        while True:
            if isinstance(target, partial):
                target = target.func
                continue
            call = inspect.getattr_static(type(target), "__call__", None)
            if inspect.isasyncgenfunction(target) or inspect.isasyncgenfunction(call):
                raise RegistrationError(
                    f"{option}: async-generator hooks are not supported"
                )
            break
    return frozen


class Hinoki:
    """A Hinoki application.

    Registering routes builds the native router; nothing connects to
    anything, so factories returning ``Hinoki`` are safe to import and call.
    The instance is itself an ASGI callable (``granian --interface asgi
    module:app``); the first call freezes the declarations.

    ``on_startup`` and ``on_shutdown`` list functions taking the worker's
    ``ModuleContext`` (``async def`` or ``def``). Startup hooks run once per
    worker after the modules have started; shutdown hooks run before they are
    closed, and only after a startup that completed.

    ``events`` lists the ``Handlers`` collections whose typed event handlers
    run, in this order (see ``hinoki.events``); an unlisted one does nothing.

    ``email_templates`` lists the ``mail.Template`` objects the application
    sends. They go to the email module the ``email: EmailSettings`` field
    implies; with your own ``EmailModule`` pass them there instead. File
    templates are read and checked when each worker starts.

    ``startup_url`` optionally reserves a public GET/HEAD endpoint that returns
    ``{"status": "ok"}`` after worker startup. It reports startup completion,
    not application, database, or event-loop health.

    ``waivers`` names the owner's waiver file applied to the startup rules; it
    must exist. Without it, ``hinoki-rules.toml`` at the project root is used.

    ``input_errors`` (an ``errors.InputErrors``, or a function as its
    ``answer``) answers request validation failures of every route that states
    none itself, in its class or group, or in a ``Mount``. ``query_coerce``
    (``Coerce.LAX``) reads the bare scalar query parameters of every route that
    states none itself, in its class or group, the way a lax ``Schema`` would.

    ``tags`` lists ``TagMetadata`` that the OpenAPI document writes, in this
    order, as its top-level ``tags``; a duplicate or invalid declaration stops
    the application at startup.
    """

    def __init__(
        self,
        *,
        settings: object | None = None,
        include: Sequence[Includable] | None = None,
        modules: Sequence[Module | type[Module]] = (),
        commands: Sequence[Command | type[Command]] | None = None,
        on_startup: Sequence[Hook] = (),
        on_shutdown: Sequence[Hook] = (),
        events: Sequence[Handlers] | None = None,
        email_templates: Sequence[TemplateBase] | None = None,
        startup_url: str | None = None,
        runtime: RuntimeConfig | None = None,
        title: str | None = None,
        version: str | None = None,
        openapi_url: str | Unset | None = UNSET,
        docs_url: str | Unset | None = UNSET,
        redoc_url: str | Unset | None = UNSET,
        llms_url: str | Unset | None = UNSET,
        openapi_version: Literal["3.1", "3.2"] | None = None,
        docs_brand: DocsBrand | Unset | None = UNSET,
        tags: Sequence[TagMetadata] = (),
        rules: RuleSet | None = None,
        enforce_rules: bool = True,
        waivers: str | Path | None = None,
        parsers: Sequence[Parser] | None = None,
        renderers: Sequence[Renderer] | None = None,
        middleware: Sequence[Middleware] | None = None,
        error_formatter: ErrorFormatter | None = None,
        error_contract: ErrorContract | None = None,
        profile: Profile | None = None,
        implicit_head: bool = True,
        input_errors: InputErrors | InputAnswer | None = None,
        db_errors: DbErrors | None = None,
        query_coerce: Coerce | None = None,
    ) -> None:
        caller = sys._getframe(1)
        # Where this application is built: hinoki.toml's ``components`` modules
        # are looked up from there when it starts, never at import.
        self._origin = (
            caller.f_globals.get("__name__", ""),
            caller.f_globals.get("__file__"),
        )
        include, events, middleware, rules, email_templates, commands = (
            self._manifest_defaults(
                caller,
                include,
                events,
                middleware,
                rules,
                email_templates,
                commands,
            )
        )
        if isinstance(settings, type) and issubclass(settings, Settings):
            settings = settings.load()  # a class: read its variables now
        self._startup_url = check_startup_url(startup_url)
        # An explicit argument wins over ``settings``, which wins over the default.
        built_in = settings if isinstance(settings, AppSettings) else None
        self._configure_profile(profile, built_in, error_formatter, error_contract)
        if self.profile is not None:
            error_formatter = error_formatter or self.profile.error_formatter
            error_contract = error_contract or self.profile.error_contract
        self._timezone = ZoneInfo(built_in.timezone) if built_in else UTC
        docs = built_in.docs if built_in else DocsSettings()
        self.settings = settings
        self.middleware = check_middleware(middleware)
        # What a GET action that does not say ``head=`` does with ``HEAD``.
        self.implicit_head = check_flag("implicit_head", implicit_head)
        # What request validation failures answer where no action, class,
        # group or ``Mount`` states it; ``None`` keeps ``422 validation_error``.
        self.input_errors = check_input_errors(input_errors)
        # How database constraint failures answer where no action, class,
        # group or ``Mount`` states it; ``None`` leaves defaults unchanged.
        self.db_errors = check_db_errors(db_errors)
        # How bare scalar query parameters read where no action, class or group
        # states it; ``None`` keeps them strict.
        self.query_coerce = check_query_coerce(query_coerce)
        self._configure_runtime(built_in, runtime)
        self._configure_docs(
            docs,
            title,
            version,
            openapi_url,
            docs_url,
            redoc_url,
            llms_url=llms_url,
            openapi_version=openapi_version,
            docs_brand=docs_brand,
        )
        self.tag_metadata = check_tag_metadata(tags)
        self._configure_policy(built_in, rules, enforce_rules, parsers, renderers)
        # An explicit waiver file wins over the project's ``hinoki-rules.toml``.
        self.waiver_file: Path | None = None if waivers is None else Path(waivers)
        self._initialize_registries(commands, on_startup, on_shutdown)
        self.errors.set_formatter(error_formatter)
        self.errors.set_wire(self.response_renderer)
        if built_in is not None or self.profile is not None:
            self.errors.set_cookie_format(self.response_settings.cookie_format)
        self.errors.set_contract(error_contract)
        self._events = EventBus(events, built_in.events if built_in else None)
        # The declared form: ``Hinoki(include=[...], modules=[...])``.
        declared = [self.module_of(m) for m in modules]
        automatic = self.settings_database(declared)
        automatic_email = self.settings_email(declared, email_templates)
        automatic_cache = self.settings_cache(declared)
        implied = [
            m for m in (automatic, automatic_email, automatic_cache) if m is not None
        ]
        if implied or declared:
            self.install(*implied, *declared)
        self._automatic_database: DatabaseModule | None = automatic
        self._automatic_email: EmailModule | None = automatic_email
        self._automatic_cache: CacheModule | None = automatic_cache
        if include:
            self.include(*include)

    @classmethod
    def _manifest_defaults(
        cls,
        caller: FrameType,
        include: Sequence[Includable] | None,
        events: Sequence[Handlers] | None,
        middleware: Sequence[Middleware] | None,
        rules: RuleSet | None,
        email_templates: Sequence[TemplateBase] | None,
        commands: Sequence[Command | type[Command]] | None,
    ) -> tuple[
        Sequence[Includable],
        Sequence[Handlers],
        Sequence[Middleware],
        RuleSet | None,
        Sequence[TemplateBase],
        Sequence[Command | type[Command]],
    ]:
        """Fill each of ``include=``, ``events=``, ``middleware=``, ``rules=``,
        ``email_templates=`` and ``commands=`` that was left out from
        ``hinoki.toml``; an explicit value, even empty, is kept. ``include``
        takes the ``[project] routes`` and the ``[[static]]`` mounts. ``rules``
        stays ``None`` when the manifest lists none."""
        manifest = (
            cls._project_manifest(caller)
            if any(
                value is None
                for value in (
                    include,
                    events,
                    middleware,
                    rules,
                    email_templates,
                    commands,
                )
            )
            else None
        )
        if manifest is None:
            return (
                include or (),
                events or (),
                middleware or (),
                rules,
                email_templates or (),
                commands or (),
            )
        return (
            (
                [*manifest.route_items(), *manifest.static_mounts()]
                if include is None
                else include
            ),
            manifest.event_handlers() if events is None else events,
            manifest.middleware_list() if middleware is None else middleware,
            manifest.rule_set() if rules is None and manifest.rules else rules,
            (
                manifest.email_template_list()
                if email_templates is None
                else email_templates
            ),
            manifest.command_list() if commands is None else commands,
        )

    @staticmethod
    def _project_manifest(caller: FrameType) -> ProjectManifest | None:
        """Without ``include=``, ``events=``, ``middleware=``, ``rules=``,
        ``email_templates=`` or ``commands=``, what ``hinoki.toml`` declares,
        when the manifest names the module that builds this application."""
        return manifest_declaring(
            caller.f_globals.get("__name__", ""), caller.f_globals.get("__file__")
        )

    def admin_settings(self) -> AdminSettings | None:
        """The app's ``admin`` settings group, or ``None`` without built-in settings."""
        return self.settings.admin if isinstance(self.settings, AppSettings) else None

    def _env_prefix(self) -> str:
        """The environment prefix declared by the app's settings class."""
        if isinstance(self.settings, AppSettings):
            return type(self.settings).__env_prefix__
        return ""

    def _configure_profile(
        self,
        profile: Profile | None,
        built_in: AppSettings | None,
        error_formatter: ErrorFormatter | None,
        error_contract: ErrorContract | None,
    ) -> None:
        """Record the profile and the response settings the app runs with: an
        explicit argument wins over the profile, which wins over the settings."""
        self.profile = checked_profile(profile)
        self.profile_overrides = frozenset(
            name
            for name, value in (
                ("error_formatter", error_formatter),
                ("error_contract", error_contract),
            )
            if value is not None
        )
        from_settings = built_in.response if built_in else None
        self.response_settings = (
            from_settings or ResponseSettings()
            if self.profile is None
            else self.profile.resolved_response(from_settings)
        )

    def profile_report(self) -> dict[str, Any] | None:
        """The profile and its effects for ``hinoki check``, or ``None``."""
        if self.profile is None:
            return None
        return self.profile.report(self.profile_overrides)

    def _configure_runtime(
        self, built_in: AppSettings | None, runtime: RuntimeConfig | None
    ) -> None:
        self.runtime = runtime or (
            built_in.runtime_config() if built_in else RuntimeConfig()
        )

    def _configure_docs(
        self,
        docs: DocsSettings,
        title: str | None,
        version: str | None,
        openapi_url: str | Unset | None,
        docs_url: str | Unset | None,
        redoc_url: str | Unset | None,
        *,
        llms_url: str | Unset | None,
        openapi_version: str | None,
        docs_brand: DocsBrand | Unset | None,
    ) -> None:
        self.title = title if title is not None else docs.title
        self.version = version if version is not None else docs.version
        self.openapi_version = (
            openapi_version if openapi_version is not None else docs.openapi_version
        )
        if self.openapi_version not in SPEC_VERSIONS:
            raise ValueError(
                f"openapi_version must be one of {sorted(SPEC_VERSIONS)}, "
                f"not {self.openapi_version!r}"
            )
        # ``None`` disables a page even when the settings enable it; unset defers.
        openapi_url = (
            docs.openapi_url if isinstance(openapi_url, Unset) else openapi_url
        )
        docs_url = docs.docs_url if isinstance(docs_url, Unset) else docs_url
        redoc_url = docs.redoc_url if isinstance(redoc_url, Unset) else redoc_url
        self.openapi_url = openapi_url
        self.docs_url = docs_url
        self.redoc_url = redoc_url
        self.llms_url = docs.llms_url if isinstance(llms_url, Unset) else llms_url
        docs_pages(openapi_url, docs_url, redoc_url)  # fail early on a bad combination
        check_llms_url(self.llms_url, openapi_url, docs_url, redoc_url)
        # ``None`` disables the brand even when the settings set one.
        brand = docs.brand if isinstance(docs_brand, Unset) else docs_brand
        docs_brand_checks.check(brand)
        self.docs_brand = brand if docs_brand_checks.enabled(brand) else None

    def _configure_policy(
        self,
        built_in: AppSettings | None,
        rules: RuleSet | None,
        enforce_rules: bool,
        parsers: Sequence[Parser] | None,
        renderers: Sequence[Renderer] | None,
    ) -> None:
        self.rules = rules
        self.enforce_rules = enforce_rules
        # Application-wide defaults for actions that declare no parsers/renderers.
        self.default_parsers = None if parsers is None else check_parsers(parsers)
        self.default_renderers = (
            None if renderers is None else check_renderers(renderers)
        )
        # ``settings.response`` JSON options: the default renderer of actions that
        # name none, and the writer of default error bodies.
        self.response_renderer = self.response_settings.json_renderer()
        if renderers is None and self.response_renderer is not None:
            self.default_renderers = (self.response_renderer,)
        self.pagination_defaults = (
            (built_in.pagination.page_size, built_in.pagination.max_page_size)
            if built_in
            else (DEFAULT_PAGE_SIZE, DEFAULT_MAX_PAGE_SIZE)
        )
        cursor_secret = built_in.pagination.cursor_secret if built_in else None
        self.cursor_defaults = (
            None if cursor_secret is None else cursor_secret.reveal(),
            built_in.pagination.cursor_ttl_seconds if built_in else None,
        )

    def _initialize_registries(
        self,
        commands: Sequence[Command | type[Command]],
        on_startup: Sequence[Hook],
        on_shutdown: Sequence[Hook],
    ) -> None:
        self.errors = ErrorRegistry()
        self._routes: list[Route] = []
        self._websockets: list[WebSocketRoute] = []
        self.has_admin = False  # an admin was included
        self._admins: list[object] = []
        self._statics: list[Static] = []
        self._page_renderers: list[PageRenderer] = []
        self._ws_router = Router()
        self._bindings: list[Binding] = []
        self._modules: list[Module] = []
        self._automatic_database = None
        self._automatic_email = None
        self._automatic_cache = None
        self._commands = _normalize_commands(commands)
        self._on_startup = check_hooks("on_startup", on_startup)
        self._on_shutdown = check_hooks("on_shutdown", on_shutdown)
        self._included_groups: set[RouteGroup] = set()
        self._router = Router()
        self._adapter: ASGIAdapter | None = None

    def now(self, clock: Clock = utc_now) -> datetime:
        """Return an aware datetime in this application's configured timezone."""
        return _read_utc(clock).astimezone(self._timezone)

    def settings_database(self, declared: list[Module]) -> DatabaseModule | None:
        """The database module implied by a ``database: DatabaseSettings`` field
        in the settings, unless the application declares its own."""
        group = getattr(self.settings, "database", None)
        if not isinstance(group, DatabaseSettings):
            return None
        if any(
            isinstance(module, DatabaseModule) or module.name == DatabaseModule.name
            for module in declared
        ):
            return None
        return DatabaseModule.from_settings(self.settings)

    def settings_email(
        self, declared: list[Module], templates: Sequence[TemplateBase] = ()
    ) -> EmailModule | None:
        """The email module implied by an ``email: EmailSettings`` field in the
        settings, unless the application declares its own. ``templates`` go to
        the implied module; they are refused when there is none."""
        group = getattr(self.settings, "email", None)
        own = any(
            isinstance(module, EmailModule) or module.name == EmailModule.name
            for module in declared
        )
        if templates and own:
            raise RegistrationError(
                "email_templates cannot reach your own EmailModule: "
                "pass them as EmailModule(settings, templates=[...])"
            )
        if not isinstance(group, EmailSettings):
            if templates:
                raise RegistrationError(
                    "email_templates needs an `email: EmailSettings` field in the "
                    "settings, or an EmailModule(settings, templates=[...])"
                )
            return None
        if own:
            return None
        return EmailModule.from_settings(self.settings, templates)

    def settings_cache(self, declared: list[Module]) -> CacheModule | None:
        """The cache module implied by a ``cache: CacheSettings`` field in the
        settings. A ``CacheModule`` in ``modules=`` next to it would be a second
        cache, so that is an error rather than a silent winner."""
        group = getattr(self.settings, "cache", None)
        if not isinstance(group, CacheSettings):
            return None
        if any(
            isinstance(module, CacheModule) or module.name == CacheModule.name
            for module in declared
        ):
            raise RegistrationError(
                "the settings declare `cache: CacheSettings` and modules= also "
                "has a CacheModule: use one cache, either the settings group or "
                "your own CacheModule"
            )
        if group.backend == "database" and not (
            isinstance(getattr(self.settings, "database", None), DatabaseSettings)
            or any(isinstance(module, DatabaseModule) for module in declared)
        ):
            raise RegistrationError(
                "cache.backend is database, which needs a "
                "`database: DatabaseSettings` field in the settings (or a "
                "DatabaseModule in modules=)"
            )
        return CacheModule.from_settings(self.settings)

    def module_of(self, module: Module | type[Module]) -> Module:
        """An instance as given, or a class built from this app's settings."""
        if isinstance(module, type):
            return module.from_settings(self.settings)
        return module

    @property
    def routes(self) -> tuple[Route, ...]:
        return tuple(self._routes)

    @property
    def websockets(self) -> tuple[WebSocketRoute, ...]:
        return tuple(self._websockets)

    @property
    def startup_url(self) -> str | None:
        """The fixed startup-probe path, if one was configured."""
        return self._startup_url

    @property
    def bindings(self) -> tuple[Binding, ...]:
        return tuple(self._bindings)

    @property
    def modules(self) -> tuple[Module, ...]:
        return tuple(self._modules)

    @property
    def commands(self) -> tuple[Command, ...]:
        """The app's explicitly registered management commands."""
        return self._commands

    @property
    def events(self) -> EventBus:
        """The typed event handlers listed in ``events=``, fixed at construction."""
        return self._events

    def blocking(self) -> AbstractContextManager[None]:
        """Blocking model, cache and client calls in synchronous code such as a
        script: ``with app.blocking(): Invoice.create(...)``.

        Entering opens the modules on a private event loop; leaving closes them.
        Application startup and shutdown hooks are not run."""
        return blocking_session(self)

    @property
    def on_startup(self) -> tuple[Hook, ...]:
        """Startup hooks, fixed when the application is constructed."""
        return self._on_startup

    @property
    def on_shutdown(self) -> tuple[Hook, ...]:
        """Shutdown hooks, fixed when the application is constructed."""
        return self._on_shutdown

    def include(self, *items: Includable) -> None:
        """Register decorated functions, ``API`` subclasses and objects that expose
        an ``api()`` (the admin). Lists and tuples of those are flattened, so a
        feature package can export one ``routes`` list, and ``Mount(prefix, ...)``
        places a feature under a path chosen here.

        All-or-nothing per call: on conflict the application is unchanged.
        """
        self._check_mutable()
        mounts = list(mount_formatters(items))
        self.errors.check_mounts(mounts)
        pending, groups, sockets = self._collect_routes(items)
        refuse_tail_paths([*pending, *sockets])
        refuse_static_overlap([*self._routes, *pending], [*self._websockets, *sockets])
        refuse_shared_names([*self._routes, *pending])
        ws_router = self._stage_websockets(sockets, pending)
        refuse_duplicate_operation_ids([*self._routes, *pending])
        pending = [self.with_defaults(route) for route in pending]
        bound = [bind(route) for route in pending]  # bad signatures fail here
        refuse_host_exemptions(
            [*self._bindings, *bound], ws_router, [*self._websockets, *sockets]
        )
        # CRUD row plans must be scoped to this app's resolved renderers and binding.
        from hinoki.runtime import rowplan  # noqa: PLC0415 - CRUD is optional here

        bound = [rowplan.with_row_wire(binding) for binding in bound]
        staged = self._stage_router(pending)
        bind_app_timezones(
            items, self._timezone, self.admin_settings(), self._env_prefix()
        )
        for mounted in flatten(items):
            self._register_included(mounted.item)
        self.has_admin = bool(self._admins)
        self._router = staged
        self._ws_router = ws_router
        self._routes.extend(pending)
        self._websockets.extend(sockets)
        self._bindings.extend(bound)
        for group in groups:
            group._include()
        self._included_groups.update(groups)
        self.errors.add_mounts(mounts)

    def _register_included(self, item: object) -> None:
        """Remember an included admin, static mount or page renderer. A page
        renderer binds the app's timezone as an admin does, but is no admin."""
        if isinstance(item, PageRenderer):
            if item not in self._page_renderers:
                self._page_renderers.append(item)
            return
        admin = admin_of(item)
        if admin is not None and admin not in self._admins:
            self._admins.append(admin)
        if isinstance(item, Static) and item not in self._statics:
            self._statics.append(item)

    def _stage_websockets(
        self, sockets: list[WebSocketRoute], pending: list[Route]
    ) -> Router:
        """A router with the WebSocket routes, refusing a path an HTTP ``GET``
        route also takes: the handshake is a ``GET``, so one would hide the other."""
        staged = Router()
        all_sockets = [*self._websockets, *sockets]
        for index, found in enumerate(all_sockets):
            try:
                staged.add("GET", found.path, index)
            except ValueError as exc:
                raise RegistrationError(
                    _websocket_conflict_message(found, all_sockets[:index], exc)
                ) from exc
        taken = {
            route.path: route
            for route in [*self._routes, *pending]
            if route.method == "GET"
        }
        for found in all_sockets:
            existing = taken.get(found.path)
            if existing is not None:
                raise RegistrationError(
                    f"{found.name}: WebSocket {found.path} "
                    f"(declared at {declared_at(found.handler)}) is also an HTTP GET "
                    f"route {existing.name} (GET {existing.path}, declared at "
                    f"{declared_at(existing.handler)}); change one path or mount one "
                    "under a distinct Mount('/prefix', ...)"
                )
        return staged

    def lookup_websocket(
        self, path: str
    ) -> tuple[WebSocketRoute, dict[str, str]] | None:
        """The WebSocket action for a path, with its path parameters."""
        raw = self._ws_router.find("GET", path)
        if raw is None:
            return None
        head, tail = raw
        if isinstance(head, int) and isinstance(tail, dict):
            return self._websockets[head], tail
        return None  # pragma: no cover - the router only stores (int, dict) pairs

    def _collect_routes(
        self, items: tuple[object, ...]
    ) -> tuple[list[Route], list[RouteGroup], list[WebSocketRoute]]:
        pending: list[Route] = []
        groups: list[RouteGroup] = []
        sockets: list[WebSocketRoute] = []
        for item, prefix, head, excluded, inputs, dbs in flatten(items):
            declared = websocket_of(item)
            if declared is not None:
                sockets.append(self._mounted(declared, prefix).resolved())
                continue
            if isinstance(item, type) and issubclass(item, API):
                sockets.extend(
                    self._mounted(found, prefix).resolved()
                    for found in item.websockets()
                )
            if isinstance(item, RouteGroup):
                if item in self._included_groups or item in groups:
                    raise RegistrationError(_duplicate_group_message(item))
                groups.append(item)
                sockets.extend(self._group_websockets(item, prefix))
            pending.extend(self._routes_in(item, prefix, head, excluded, inputs, dbs))
        return pending, groups, sockets

    def _routes_in(
        self,
        item: object,
        prefix: str,
        head: bool | None,
        excluded: tuple[SecurityHeader, ...] | None,
        inputs: InputErrors | None,
        dbs: DbErrors | None,
    ) -> list[Route]:
        """The routes of one included item under its prefix and mount scope."""
        bind_mount = getattr(item, "bind_mount", None)
        if callable(bind_mount):
            bind_mount(prefix)  # e.g. the admin builds its links from it
        found = self.routes_of(item)
        refuse_bare_paths(found)
        scoped = inputs if inputs is not None else self.input_errors
        scoped_db = dbs if dbs is not None else self.db_errors
        return [
            self._coerced(
                self._mounted(route, prefix, head, excluded, scoped, scoped_db)
            )
            for route in found
        ]

    def _coerced(self, route: Route) -> Route:
        """``route`` with the application's ``query_coerce`` unless it has one."""
        if self.query_coerce is None or route.query_coerce is not None:
            return route
        return dataclasses.replace(route, query_coerce=self.query_coerce)

    def _group_websockets(self, group: RouteGroup, prefix: str) -> list[WebSocketRoute]:
        collected: list[WebSocketRoute] = []
        for handler in group.websockets:
            declared = websocket_of(handler)
            if declared is None:
                raise RegistrationError("a RouteGroup contains an undecorated action")
            collected.append(self._mounted(declared, prefix).resolved())
        return collected

    @staticmethod
    def _mounted[R: (Route, WebSocketRoute)](
        route: R,
        prefix: str,
        implicit_head: bool | None = None,
        excluded: tuple[SecurityHeader, ...] | None = None,
        input_errors: InputErrors | None = None,
        db_errors: DbErrors | None = None,
    ) -> R:
        changes: dict[str, object] = {}
        if prefix:
            keep_slash = isinstance(route, Route) and getattr(
                route.handler, KEEP_TRAILING_SLASH_ATTR, False
            )
            changes["path"] = prefix + (
                "" if route.path == "/" and not keep_slash else route.path
            )
        if (
            isinstance(route, Route)
            and excluded is not None
            and route.excluded_security_headers is None
        ):
            changes["excluded_security_headers"] = excluded
        if (
            isinstance(route, Route)
            and input_errors is not None
            and route.input_errors is None
        ):
            changes["input_errors"] = input_errors
        if (
            isinstance(route, Route)
            and db_errors is not None
            and route.db_errors is None
        ):
            changes["db_errors"] = db_errors
        if (
            isinstance(route, Route)
            and route.method == "GET"
            and route.head is None
            and implicit_head is not None
        ):
            changes["head"] = implicit_head
        return dataclasses.replace(route, **changes) if changes else route  # type: ignore[arg-type]

    def _stage_router(self, pending: list[Route]) -> Router:
        staged = Router()
        for index, route in enumerate(self._routes):
            staged.add(route.method, route.path, index)
        for offset, route in enumerate(pending):
            try:
                staged.add(route.method, route.path, len(self._routes) + offset)
            except ValueError as exc:
                existing = [*self._routes, *pending[:offset]]
                raise RegistrationError(
                    _route_conflict_message(route, existing, exc)
                ) from exc
        return staged

    @staticmethod
    def routes_of(item: object) -> list[Route]:
        """The routes an item declares: an API class, a decorated function, or an
        object exposing ``api()`` (the admin)."""
        exposed = getattr(item, "api", None)
        if not isinstance(item, type) and callable(exposed):
            item = exposed()
        if isinstance(item, RouteGroup):
            if not item.handlers and not item.websockets:
                raise RegistrationError("a RouteGroup must declare at least one action")
            routes = [route_of(handler) for handler in item.handlers]
            if any(route is None for route in routes):
                raise RegistrationError("a RouteGroup contains an undecorated action")
            return [route for route in routes if route is not None]
        if isinstance(item, type) and issubclass(item, API):
            return list(item.routes())
        route = route_of(item)
        if route is None:
            hint = (
                "; export a list of its routes and include that"
                if isinstance(item, ModuleType)
                else ""
            )
            raise RegistrationError(
                f"{item!r} is neither an API class nor a decorated function{hint}"
            )
        return [route]

    def inherited_parsers(self, route: Route) -> tuple[Parser, ...]:
        """Parsers for an action without its own: the application's, unless
        an upload action needs multipart and they do not include it."""
        parsers = self.default_parsers or route.parsers
        has_multipart = any(isinstance(item, MultiPartParser) for item in parsers)
        if not has_multipart and declares_upload(route):
            return UPLOAD_PARSERS
        source = declared_source(route)
        if source is None:
            return parsers
        usable = tuple(p for p in parsers if accepts_source(source, p))
        return usable or SOURCE_DEFAULTS[source.kind]

    def with_defaults(self, route: Route) -> Route:
        """The route with this application's default parsers/renderers filled in
        where the action did not choose its own."""
        changes: dict[str, Any] = {}
        if route.parsers is DEFAULT_PARSERS:
            parsers = self.inherited_parsers(route)
            if parsers is not route.parsers:
                changes["parsers"] = parsers
        if self.default_renderers is not None and route.renderers is DEFAULT_RENDERERS:
            changes["renderers"] = self.default_renderers
        if route.pagination is not None:
            try:
                changes["pagination"] = self.resolved_pagination(route.pagination)
            except ValueError as exc:
                raise RegistrationError(f"{route.name}: pagination {exc}") from exc
        if self.middleware:
            changes["middleware"] = (*self.middleware, *route.middleware)
        if route.method == "GET" and route.head is None:
            changes["head"] = self.implicit_head
        return dataclasses.replace(route, **changes) if changes else route

    def resolved_pagination(self, strategy: Pagination) -> Pagination:
        if isinstance(strategy, CursorPagination):
            return strategy.resolved(*self.pagination_defaults, *self.cursor_defaults)
        return strategy.resolved(*self.pagination_defaults)

    def install(self, *modules: Module) -> None:
        """Install modules and include their APIs.

        The whole graph (names, requirements, cycles) is validated here, so a
        broken graph fails in the factory, not in a worker. Nothing opens.
        """
        self._check_mutable()
        installed = self._modules
        replaced = [
            automatic
            for automatic in (
                self._automatic_database,
                self._automatic_email,
                self._automatic_cache,
            )
            if automatic is not None
            and any(isinstance(module, type(automatic)) for module in modules)
        ]
        # Validate and include first; a failed installation must preserve the
        # settings-provided modules and allow a later replacement attempt.
        installed = [module for module in installed if module not in replaced]
        order_modules([*installed, *modules])
        self.include(*(api for module in modules for api in module.apis))
        self._modules[:] = [*installed, *modules]
        if self._automatic_database in replaced:
            self._automatic_database = None
        if self._automatic_email in replaced:
            self._automatic_email = None
        if self._automatic_cache in replaced:
            self._automatic_cache = None

    def _lookup_method_not_allowed(
        self, method: str, path: str, allowed: list[str]
    ) -> Found | MethodNotAllowed:
        # Method names are case-sensitive: only an exact HEAD borrows GET,
        # which is also the only spelling the adapter strips the body for.
        get = self.lookup("GET", path) if "GET" in allowed else None
        if isinstance(get, Found) and self._routes[get.action].head is not False:
            if method == "HEAD":
                return get
            if "HEAD" not in allowed:
                index = allowed.index("GET") + 1
                return MethodNotAllowed([*allowed[:index], "HEAD", *allowed[index:]])
        return MethodNotAllowed(list(allowed))

    def lookup(self, method: str, path: str) -> Found | MethodNotAllowed | None:
        """Distinguish a match, a wrong method and an unknown path.

        HEAD resolves through a matching GET route, unless that action has
        ``head=False``. Method-not-allowed results advertise HEAD whenever it
        resolves for the path.
        """
        raw = self._router.find(method, path)
        if raw is None:
            return None
        head, tail = raw
        if isinstance(head, int) and isinstance(tail, dict):
            return Found(head, tail)
        if isinstance(head, str) and isinstance(tail, list):
            return self._lookup_method_not_allowed(method, path, tail)
        raise RuntimeError("unexpected router answer")

    def resolve(self, method: str, path: str) -> tuple[Route, dict[str, str]] | None:
        """Find the action for a request line; ``None`` if unknown or the
        method is not allowed (use ``lookup`` to tell them apart)."""
        found = self.lookup(method, path)
        if isinstance(found, Found):
            return self._routes[found.action], found.params
        return None

    def openapi(self) -> dict[str, Any]:
        """The OpenAPI document (3.2 by default, 3.1 with ``openapi_version``)."""
        return OpenAPIBuilder(
            self, self.title, self.version, self.openapi_version
        ).build()

    def asgi(self) -> ASGIAdapter:
        """The ASGI adapter for this worker; builds and validates bindings once."""
        if self._adapter is None:
            self.prepare()
            adapter = ASGIAdapter(self)  # bad signatures fail here
            self.enforce()
            if self.profile is not None:
                log.info(
                    "profile %s: %d app effects active",
                    self.profile.name,
                    self.profile.app_effects(),
                )
            self._adapter = adapter
        return self._adapter

    def prepare(self) -> None:
        """Startup work that reads files, run once per process before the adapter
        is built (never at import): each ``http.Static`` mount walks its
        directory, and each included ``ui.PageRenderer`` reads its templates and
        builds its stylesheet. Idempotent; a directory that cannot be served, or
        a route rendering with a page renderer this application does not
        include, stops startup with a ``RegistrationError``. Components are
        loaded and checked too (``load_components``), and each included admin
        reads its built-in components, stylesheet, script and icons. The app's
        templates directory (``[ui] templates`` in ``hinoki.toml``) is given
        to every page renderer and admin first, with ``[ui] theme`` for
        those given no theme; a template that cannot be composed, or a theme
        that cannot be read, stops startup with a ``RegistrationError``."""
        for static in self._statics:
            static.prepare()
        app_templates = self.app_templates()
        try:
            theme, base = self.app_theme()
            self.load_components()
            self._prepare_templates(theme, base, app_templates)
        except (TemplateError, ValueError) as exc:
            raise RegistrationError(str(exc)) from exc

    def _prepare_templates(
        self,
        theme: ThemeChoice | None,
        base: Path | None,
        app_templates: TemplatesDirectory | None,
    ) -> None:
        """Give each included admin and page renderer ``[ui] theme`` and the
        app's templates directory, then read and compose their templates."""
        for admin in self._admins:
            bind_theme(admin, theme, base)
            bind_templates(admin, app_templates)
            prepare = getattr(admin, "prepare", None)
            if callable(prepare):
                prepare()
        self._check_page_renderers()
        for renderer in self._page_renderers:
            bind_theme(renderer, theme, base)
            bind_templates(renderer, app_templates)
            renderer.prepare()

    def app_theme(self) -> tuple[ThemeChoice | None, Path | None]:
        """``[ui] theme`` in the ``hinoki.toml`` that declares this
        application, unread, and that file's directory; else ``None``."""
        manifest = manifest_declaring(*self._origin)
        if manifest is None:
            return None, None
        if not manifest.ui_theme:
            return None, manifest.root
        origin = f"[ui] theme in {manifest.path.name}"
        return choose(manifest.ui_theme, origin), manifest.root

    def _check_page_renderers(self) -> None:
        for route in self._routes:
            for renderer in route.renderers:
                if (
                    isinstance(renderer, PageRenderer)
                    and renderer not in self._page_renderers
                ):
                    raise RegistrationError(
                        f"{route.name} uses {renderer!r} in renderers= that this "
                        "application does not include; add it to include=[...]"
                    )

    def app_templates(self) -> TemplatesDirectory | None:
        """The app's templates directory, ``[ui] templates`` in the
        ``hinoki.toml`` that declares this application, or ``None``."""
        manifest = manifest_declaring(*self._origin)
        directory = manifest.templates_directory if manifest is not None else None
        if manifest is None or directory is None:
            return None
        return TemplatesDirectory(
            directory,
            origin=f"[ui] templates in {manifest.path.name}",
            against=f"resolved against {manifest.root}, the directory of "
            f"{manifest.path.name}",
        )

    def check_templates(self) -> None:
        """Read and compose every template as startup does (``hinoki check``):
        ``[ui] theme`` and the app's templates directory with the built-in
        components, and each included admin and page renderer with its own
        theme and override directory. A problem raises ``RegistrationError``
        whose cause lists every problem it found."""
        directory = self.app_templates()
        try:
            theme, base = self.app_theme()
            if theme is not None or directory is not None:
                Templates(
                    theme=theme or "studio",
                    theme_base=base,
                    directories=(directory,) if directory is not None else (),
                    owner="hinoki check",
                ).prepare()
            self._prepare_templates(theme, base, directory)
        except (TemplateError, ValueError) as exc:
            raise RegistrationError(str(exc)) from exc

    def load_components(self) -> None:
        """Import the ``components`` modules that ``hinoki.toml`` declares for
        this application's apps, then load and check every ``ui.Component``
        subclass reachable as a module-level class (``hinoki.ui.components``).
        A class made inside a function is checked when it is first rendered.
        A module that cannot be imported, or a bad template, raises
        ``RegistrationError`` naming the class, the file and the position."""
        try:
            manifest = manifest_declaring(*self._origin)
            if manifest is not None:
                manifest.import_components()
            load_components(
                manifest.templates_directory if manifest is not None else None
            )
        except (ProjectError, TemplateError) as exc:
            raise RegistrationError(str(exc)) from exc

    def _import_project_models(self) -> None:
        """Import the models of the project that declares this application: a
        model no route uses yet is still a model the rules must see."""
        try:
            manifest = manifest_declaring(*self._origin)
            if manifest is not None:
                manifest.import_models()
        except ProjectError as exc:
            if self.enforce_rules:
                raise RegistrationError(str(exc)) from exc
            log.warning("%s", exc)

    def enforce(self) -> None:
        """Fail with every startup-rule violation when rules are enforced. With
        ``enforce_rules=False`` the diagnostics are only logged. The owner's
        waivers apply as in ``hinoki check``: ``waivers=`` when given, else the
        project's ``hinoki-rules.toml``. An invalid waiver file always fails."""
        if self.rules is None:
            return
        try:
            waivers = read_waivers(self.waiver_file)
        except WaiverError as exc:
            raise RegistrationError(f"invalid waivers: {exc}") from exc
        self._import_project_models()
        diagnostics = apply_waivers(
            self.rules.run(Project(self), Phase.STARTUP), waivers, utc_today()
        )
        # Only startup rules ran, so an unused waiver may belong to a static rule.
        expired = [d for d in diagnostics if d.rule_id == EXPIRED]
        broken = failing(diagnostics)
        report = "\n".join(d.text() for d in (*broken, *expired))
        if self.enforce_rules and broken:
            raise RegistrationError(f"{len(broken)} rule violation(s):\n{report}")
        if report:
            log.warning(
                "%d rule violation(s), %d expired waiver(s):\n%s",
                len(broken),
                len(expired),
                report,
            )

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: Any, send: Any
    ) -> None:
        try:
            adapter = self.asgi()
        except RegistrationError as exc:
            if scope["type"] != "lifespan":
                raise
            await receive()
            await send({"type": "lifespan.startup.failed", "message": str(exc)})
            return
        await adapter(scope, receive, send)

    def error_handler(self, kind: type[Exception]) -> ErrorRegistrar:
        """Decorator: answer ``kind`` with a function of the exception that returns
        the ``APIError`` to send. It returns the function unchanged.

            @app.error_handler(stripe.CardError)
            def card_error(error: stripe.CardError) -> errors.APIError:
                return errors.APIError(error.user_message, status=402)

        Errors that already are ``APIError`` subclasses need no handler.
        """
        self._check_mutable()
        return self.errors.handle(kind)

    def _check_mutable(self) -> None:
        if self._adapter is not None:
            raise RegistrationError("application is already serving; it is frozen")


def _find_conflicting_route(route: Route, existing: Sequence[Route]) -> Route | None:
    """The earlier route in ``existing`` that conflicts with ``route``."""
    for candidate in existing:
        if candidate.method == route.method and candidate.path == route.path:
            return candidate
    for candidate in existing:
        if candidate.method != route.method:
            continue
        probe = Router()
        probe.add(candidate.method, candidate.path, 0)
        try:
            probe.add(route.method, route.path, 1)
        except ValueError:
            return candidate
    return None


def _route_conflict_message(
    route: Route, existing: Sequence[Route], exc: ValueError
) -> str:
    conflict = _find_conflicting_route(route, existing)
    if conflict is None:
        return (
            f"{route.name} ({route.method} {route.path}, declared at "
            f"{declared_at(route.handler)}): {exc}; change the path or HTTP method, "
            "or mount under a distinct Mount('/prefix', ...)"
        )
    fix = (
        "remove the duplicate include or mount one under a distinct "
        "Mount('/prefix', ...)"
        if conflict.handler is route.handler
        else "change one route's path or HTTP method, or mount one under a distinct "
        "Mount('/prefix', ...)"
    )
    return (
        f"{route.name} ({route.method} {route.path}, declared at "
        f"{declared_at(route.handler)}) conflicts with {conflict.name} "
        f"({conflict.method} {conflict.path}, declared at "
        f"{declared_at(conflict.handler)}): {exc}; {fix}"
    )


def _find_conflicting_websocket(
    socket: WebSocketRoute, existing: Sequence[WebSocketRoute]
) -> WebSocketRoute | None:
    for candidate in existing:
        if candidate.path == socket.path:
            return candidate
    for candidate in existing:
        probe = Router()
        probe.add("GET", candidate.path, 0)
        try:
            probe.add("GET", socket.path, 1)
        except ValueError:
            return candidate
    return None


def _websocket_conflict_message(
    socket: WebSocketRoute, existing: Sequence[WebSocketRoute], exc: ValueError
) -> str:
    conflict = _find_conflicting_websocket(socket, existing)
    if conflict is None:
        return (
            f"{socket.name} (WebSocket {socket.path}, declared at "
            f"{declared_at(socket.handler)}): {exc}; change the path or mount under "
            "a distinct Mount('/prefix', ...)"
        )
    return (
        f"{socket.name} (WebSocket {socket.path}, declared at "
        f"{declared_at(socket.handler)}) conflicts with {conflict.name} "
        f"(WebSocket {conflict.path}, declared at {declared_at(conflict.handler)}): "
        f"{exc}; change one WebSocket path or mount one under a distinct "
        "Mount('/prefix', ...)"
    )


def _duplicate_group_message(group: RouteGroup) -> str:
    label = f"RouteGroup(prefix={group.prefix!r})" if group.prefix else "RouteGroup"
    first = next(iter(group.handlers), None) or next(iter(group.websockets), None)
    where = f" (first action at {declared_at(first)})" if first is not None else ""
    return (
        f"{label}{where} can be included only once; include each RouteGroup once "
        "or create a separate RouteGroup for each Mount"
    )


def refuse_duplicate_operation_ids(routes: Sequence[Route]) -> None:
    """An ``operation_id`` names one operation in the OpenAPI document."""
    seen: dict[str, Route] = {}
    for route in routes:
        if not route.operation_id or not documented(route):
            continue
        first = seen.setdefault(route.operation_id, route)
        if first is not route:
            raise RegistrationError(
                f"operation_id {route.operation_id!r} is declared by "
                f"{first.name} ({first.method} {first.path}, declared at "
                f"{declared_at(first.handler)}) and {route.name} "
                f"({route.method} {route.path}, declared at "
                f"{declared_at(route.handler)}); it must be unique — give one "
                "action a distinct operation_id=..."
            )


def refuse_bare_paths(routes: Sequence[Route]) -> None:
    """An empty route path only means something inside an API class or RouteGroup,
    where it resolves to that prefix; a route that reaches the app still unmounted
    with an empty path has no location to serve."""
    for route in routes:
        if not route.path.startswith("/"):
            raise RegistrationError(
                f"{route.name}: route path must start with '/': {route.path!r}"
            )


def refuse_shared_names(routes: Sequence[Route]) -> None:
    """Two different API classes must not give an action the same qualified name:
    one rule pattern, waiver or MCP tool would then silently cover both. The same
    class mounted twice keeps one name."""
    owners: dict[str, tuple[type, Route]] = {}
    for route in routes:
        if route.owner is None:
            continue
        name = qualified(route)
        first = owners.setdefault(name, (route.owner, route))
        if first[0] is not route.owner:
            other = first[1]
            raise RegistrationError(
                f"{name} is declared by two classes "
                f"({other.method} {other.path} at {declared_at(first[0])} and "
                f"{route.method} {route.path} at {declared_at(route.owner)}); "
                + shared_name_hint(route)
            )


def shared_name_hint(route: Route) -> str:
    """How to tell two same-named actions apart: a ``ui.PageRenderer`` is
    named after its ``assets`` path, so only another path does."""
    if getattr(route.handler, ASSET_ATTR, False):
        return (
            f"two ui.PageRenderer serve {route.path.removesuffix('/{*path}')}; "
            "give each renderer its own assets="
        )
    return "give one a distinct class name, or crud(..., name=...)"


def refuse_host_exemptions(
    bindings: Sequence[Binding],
    ws_router: Router,
    websockets: Sequence[WebSocketRoute],
) -> None:
    """``check_host=False`` only on a literal path that reads the same decoded or
    not, that no WebSocket route matches, for an action that reads no session.
    The bindings of earlier ``include()`` calls are checked again: a WebSocket
    route added later may match their path."""
    for binding in bindings:
        route = binding.route
        if route.check_host:
            continue
        refused = f"{route.name}: check_host=False"
        if "{" in route.path:
            raise RegistrationError(f"{refused} needs a literal path, got {route.path}")
        if "%" in route.path or not route.path.isascii():
            raise RegistrationError(
                f"{refused} needs an ASCII path without '%', got {route.path}"
            )
        if binding.needs_session:
            raise RegistrationError(
                f"{refused} cannot be used on an action that reads the session"
            )
        found = ws_router.find("GET", route.path)
        if found is not None:
            socket = websockets[cast(int, found[0])]
            raise RegistrationError(
                f"{refused}: {route.path} is also matched by WebSocket route "
                f"{socket.name}, whose handshake always checks the host"
            )


class MountedItem(NamedTuple):
    """An included item with the prefix, ``implicit_head`` and security header
    exclusion of its mounts (the nearest mount that names one wins)."""

    item: object
    prefix: str
    implicit_head: bool | None
    excluded_security_headers: tuple[SecurityHeader, ...] | None = None
    input_errors: InputErrors | None = None
    db_errors: DbErrors | None = None


def mount_formatters(
    items: Sequence[object], prefix: str = ""
) -> Iterator[tuple[str, ErrorFormatter]]:
    """``(full prefix, formatter)`` of each ``Mount`` with an ``error_formatter``."""
    for item in items:
        if isinstance(item, Mount):
            full = prefix + item.prefix
            if item.error_formatter is not None:
                yield full, item.error_formatter
            yield from mount_formatters(item.items, full)
        elif isinstance(item, list | tuple):
            yield from mount_formatters(item, prefix)


def _mount_scope(
    item: Mount,
    prefix: str,
    implicit_head: bool | None,
    excluded: tuple[SecurityHeader, ...] | None,
    input_errors: InputErrors | None,
    db_errors: DbErrors | None,
) -> tuple[
    str,
    bool | None,
    tuple[SecurityHeader, ...] | None,
    InputErrors | None,
    DbErrors | None,
]:
    return (
        prefix + item.prefix,
        implicit_head if item.implicit_head is None else item.implicit_head,
        excluded
        if item.excluded_security_headers is None
        else item.excluded_security_headers,
        input_errors if item.input_errors is None else item.input_errors,
        db_errors if item.db_errors is None else item.db_errors,
    )


def flatten(
    items: Sequence[object],
    prefix: str = "",
    implicit_head: bool | None = None,
    excluded: tuple[SecurityHeader, ...] | None = None,
    input_errors: InputErrors | None = None,
    db_errors: DbErrors | None = None,
) -> Iterator[MountedItem]:
    """``MountedItem(item, prefix, implicit_head, excluded, input_errors, db_errors)``
    for the items of ``include``: nested lists and tuples are spread in place and
    a ``Mount`` adds its prefix, ``implicit_head``, header exclusion,
    ``input_errors`` and ``db_errors`` to what it holds."""
    for item in items:
        if isinstance(item, Mount):
            next_prefix, next_head, next_excluded, next_inputs, next_dbs = _mount_scope(
                item, prefix, implicit_head, excluded, input_errors, db_errors
            )
            yield from flatten(
                item.items,
                next_prefix,
                next_head,
                next_excluded,
                next_inputs,
                next_dbs,
            )
        elif isinstance(item, list | tuple):
            yield from flatten(
                item, prefix, implicit_head, excluded, input_errors, db_errors
            )
        else:
            yield MountedItem(
                item, prefix, implicit_head, excluded, input_errors, db_errors
            )
