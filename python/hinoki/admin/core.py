"""Admin: the site object that registers models and builds the API."""

from __future__ import annotations

import inspect
import os
import re
import types
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, tzinfo
from pathlib import Path
from typing import Any, overload
from urllib.parse import quote, urlencode

from hinoki.access import Access
from hinoki.admin.actions import (
    ActionSpec,
    AuditSink,
    HistorySource,
    ParsedPath,
    action_view,
    build_action_spec,
    check_permissions,
    is_async,
    parse_admin_path,
)
from hinoki.admin.components import Components, logo_fragment
from hinoki.admin.confirm import ConfirmText
from hinoki.admin.csrf import COOKIE as CSRF_COOKIE
from hinoki.admin.csrf import Csrf
from hinoki.admin.detail import DetailPage, check_detail_class, detail_handler
from hinoki.admin.modeladmin import ModelAdmin
from hinoki.admin.pages import PageSpec, build_spec, check_permission, page_view
from hinoki.admin.parts import Event, Link
from hinoki.admin.site import DASHBOARD_STATS, SECURITY_HEADERS, find_registration
from hinoki.admin.staging import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ENTRIES,
    open_stores,
)
from hinoki.admin.templates import Templates, TemplatesDirectory, placeholders
from hinoki.admin.themes import Theme
from hinoki.admin.users.auth import (
    BASE_PERMISSION,
    EVERYTHING,
    AdminSessionAuth,
)
from hinoki.admin.users.auth import (
    COOKIE as SESSION_COOKIE,
)
from hinoki.admin.users.service import ACTIONS, AdminAccounts
from hinoki.admin.users.useradmin import ADMIN_TABLES, UserAdmin
from hinoki.admin.views import (
    ASSETS,
    AUTH_VIEWS,
    HASHING_VIEWS,
    PUBLIC_VIEWS,
    ROUTES,
    VIEWS,
)
from hinoki.api import API
from hinoki.auth import Caller
from hinoki.errors import RegistrationError
from hinoki.fields import SecretInput
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import Model
from hinoki.orm.naming import table_names_conflict
from hinoki.parsers import FormParser, MultiPartParser, Parser
from hinoki.renderers import HTMLRenderer
from hinoki.routing import (
    KEEP_TRAILING_SLASH_ATTR,
    THEME_ASSETS_ATTR,
    Options,
    RouteDeclaration,
    check_flag,
)
from hinoki.schema import Schema
from hinoki.settings import MAX_BODY_LIMIT, AdminSettings
from hinoki.ui.theme_sources import ThemeChoice, ThemeRequest, choose

SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
PARAM_NAME = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
RESERVED = frozenset({"static", "search", "login", "logout", "password", "mfa"})
MAX_DASHBOARD_STATS = 24


def slash_redirect_view(
    param_names: tuple[str, ...],
) -> Callable[..., Awaitable[Response]]:
    """Redirect a slashless admin GET path to its trailing-slash canonical URL."""

    async def redirect(
        self: API,
        request: Request,
        **_params: str,
    ) -> Response:
        _ = self
        path = request.path.rstrip("/") + "/"
        target = "/" + quote(path, safe="/:@!$&'()*+,;=-._~").lstrip("/\\")
        pairs = [
            (key, value) for key in request.GET for value in request.GET.getlist(key)
        ]
        if pairs:
            target = f"{target}?{urlencode(pairs)}"
        return Response(308, headers=[("location", target)])

    params = [
        inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("request", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        *(
            inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=str)
            for name in param_names
        ),
    ]
    redirect.__dict__["__signature__"] = inspect.Signature(
        params, return_annotation=Response
    )
    redirect.__annotations__ = {
        "self": API,
        "request": Request,
        **dict.fromkeys(param_names, str),
        "return": Response,
    }
    return redirect


def _validate_audit(audit: AuditSink | None, audit_models: bool) -> bool:
    if audit is not None and not is_async(audit):
        raise RegistrationError("admin: audit sink must be an async callable")
    audit_models_flag = check_flag("audit_models", audit_models)
    if audit_models_flag and audit is None:
        raise RegistrationError("admin: audit_models=True requires an audit= sink")
    return audit_models_flag


def _validate_dashboard_stats(value: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_DASHBOARD_STATS
    ):
        raise ValueError(
            f"dashboard_stats must be an integer between 1 and {MAX_DASHBOARD_STATS}"
        )
    return value


def clone(function: Callable[..., Any], name: str) -> Callable[..., Any]:
    """A copy of ``function`` so each admin declares its own routes."""
    copy = types.FunctionType(
        function.__code__,
        function.__globals__,
        name,
        function.__defaults__,
        function.__closure__,
    )
    copy.__kwdefaults__ = function.__kwdefaults__
    copy.__annotations__ = dict(function.__annotations__)
    copy.__qualname__ = name
    if hasattr(function, "__signature__"):
        copy.__signature__ = function.__signature__  # type: ignore[attr-defined]
    return copy


def no_secret_message(env_prefix: str = "") -> str:
    """The error for an admin with no secret; with the settings class prefix it
    names the real environment variable."""
    variable = (
        f"{env_prefix}ADMIN__SECRET"
        if env_prefix
        else '<prefix>ADMIN__SECRET, for example BLOG_ADMIN__SECRET with prefix="BLOG_"'
    )
    return (
        "admin: no secret to sign its forms with; set `admin.secret` in the app's "
        f"settings (environment variable {variable}, at least 32 bytes) "
        "or pass Admin(secret=...)"
    )


NO_SECRET_MESSAGE = no_secret_message()


def check_per_page(value: object, owner: str, error: type[Exception]) -> None:
    maximum = 500
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= maximum
    ):
        raise error(f"{owner}: per_page must be an integer from 1 to {maximum}")


class Admin:
    """The admin site: prefix, access policy, theme and registered models."""

    def __init__(  # noqa: PLR0913 - keyword-only site options
        self,
        *,
        access: Access | None = None,
        users: AdminAccounts | None = None,
        manage_users: bool = True,
        secret: SecretInput | None = None,
        prefix: str | None = None,
        theme: str | os.PathLike[str] | Theme | None = None,
        templates: str | None = None,
        site: str = "Admin",
        per_page: int = 20,
        show_count: bool = False,
        tagline: str = "",
        workspace: str = "Workspace",
        links: tuple[Link, ...] = (),
        logout_url: str = "",
        role: Callable[[Caller[Any]], str] | None = None,
        activity: Callable[[Caller[Any]], Awaitable[list[Event]]] | None = None,
        audit: AuditSink | None = None,
        audit_models: bool = False,
        history: HistorySource | None = None,
        dashboard: tuple[str, ...] = (),
        dashboard_stats: int = DASHBOARD_STATS,
        secure_cookies: bool | None = None,
        logo: str = "",
        implicit_head: bool | None = None,
        trailing_slash: bool = False,
        stage_dir: str | os.PathLike[str] | None = None,
        stage_max_entries: int = DEFAULT_MAX_ENTRIES,
        stage_max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        check_per_page(per_page, "Admin", ValueError)
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError("prefix must start with '/' and not end with '/'")
        if access is not None and users is not None:
            raise ValueError("pass access= (your own sign-in) or users=, not both")
        audit_models_flag = _validate_audit(audit, audit_models)
        if history is not None and not is_async(history):
            raise RegistrationError("admin: history must be an async callable")
        self.dashboard_stats = _validate_dashboard_stats(dashboard_stats)
        if access is None and users is None:
            users = AdminAccounts()  # the default: the admin's own users
        self.users = users
        self.access: Access = access or Access(
            auth=AdminSessionAuth(self), permissions=[BASE_PERMISSION]
        )
        self.secure_cookies = secure_cookies
        self._csrf = (
            Csrf(secret, self.cookie_name(CSRF_COOKIE)) if secret is not None else None
        )
        self._prefix = prefix
        self.per_page = per_page
        self.show_count = show_count
        self._served: str | None = None  # the prefix of the routes, once built
        self.mount = ""  # set when the admin is included under a ``Mount``
        self.site = site
        self.logo_mark = logo_fragment(logo)
        self.tagline = tagline
        self.workspace = workspace
        self.links = links
        self.logout_url = logout_url
        self.role = role or default_role
        self.activity = activity
        self.audit = audit
        self.history = history
        self.audit_models: bool = audit_models_flag
        self.dashboard = dashboard
        self.timezone: tzinfo = UTC
        self._bound_timezone: tzinfo | None = None
        self._templates_directory = templates
        self._app_templates: tuple[TemplatesDirectory, ...] = ()
        self._theme_given = theme is not None
        self._theme_from_settings = False
        self.theme_base: Path | None = None  # where a relative theme path is read
        self.models: dict[str, ModelAdmin[Any]] = {}
        self.pages: dict[str, PageSpec] = {}
        self.actions: dict[str, ActionSpec] = {}
        self._stage_given = stage_dir is not None
        self.staging, self.outcomes = open_stores(
            stage_dir, stage_max_entries, stage_max_bytes
        )
        self._custom_shapes: set[tuple[str, tuple[str, ...]]] = set()
        self._param_names: dict[tuple[str, ...], str] = {}
        self.manage_users = manage_users
        self.trailing_slash: bool = check_flag("trailing_slash", trailing_slash)
        self.implicit_head: bool | None = (
            None
            if implicit_head is None
            else check_flag("implicit_head", implicit_head)
        )
        self.use_theme("studio" if theme is None else theme, "Admin(theme=...)")

    def use_theme(
        self, theme: str | os.PathLike[str] | ThemeChoice, origin: str = "admin"
    ) -> None:
        """Use ``theme``: the override directory is checked now; a theme name
        or directory, the built-in components and the assets are read when
        the application starts (``prepare``) or on first use."""
        choice = theme if isinstance(theme, ThemeRequest) else choose(theme, origin)
        self.templates = Templates(
            self._templates_directory,
            choice,
            directories=self._app_templates,
            theme_base=self.theme_base,
        )
        self.parts = Components(self.templates, self.timezone)
        self._digests: dict[str, str] | None = None

    @property
    def theme(self) -> Theme:
        """The theme; a name or directory is read the first time it is needed."""
        return self.templates.theme

    def bind_theme(self, choice: ThemeChoice | None, base: Path | None) -> None:
        """Called by ``Hinoki.prepare()``: ``[ui] theme`` when neither
        ``theme=`` nor the ``admin.theme`` setting chose one, and the directory
        a relative theme path is read from."""
        self.theme_base = base
        self.templates.theme_base = base
        if choice is not None and not (self._theme_given or self._theme_from_settings):
            self.use_theme(choice)

    def bind_app_templates(self, directory: Path | TemplatesDirectory) -> None:
        """Read the app's templates directory too, above the built-in
        components: ``Hinoki.prepare()`` passes ``[ui] templates`` before
        preparing the admin, so its pages can place ``ui.use`` blocks."""
        if not isinstance(directory, TemplatesDirectory):
            directory = TemplatesDirectory(Path(directory))
        self._app_templates = (directory,)
        self.templates.directories = self._app_templates

    def prepare(self) -> None:
        """Read the built-in components, stylesheet, script and icons, once
        per process; ``Hinoki.prepare()`` calls it when a worker starts."""
        self.templates.prepare()

    @property
    def digests(self) -> dict[str, str]:
        """The version of ``admin.css`` and ``admin.js`` in their links."""
        if self._digests is None:
            self._digests = {
                "admin.css": digest(self.templates.stylesheet()),
                "admin.js": digest(self.templates.script()),
            }
        return self._digests

    def cookie_name(self, name: str) -> str:
        """``__Secure-`` before the name when the admin is told its cookies are
        always secure (``secure_cookies=True``): a browser then refuses to set it
        over plain HTTP, so a sibling site cannot plant it."""
        return f"__Secure-{name}" if self.secure_cookies else name

    @property
    def session_cookie(self) -> str:
        return self.cookie_name(SESSION_COOKIE)

    @property
    def csrf(self) -> Csrf:
        if self._csrf is None:
            raise RegistrationError(NO_SECRET_MESSAGE)
        return self._csrf

    @property
    def accounts(self) -> AdminAccounts:
        if self.users is None:
            raise RegistrationError("admin: this site has no users= accounts")
        return self.users

    def bind_settings(
        self, settings: AdminSettings | None, env_prefix: str = ""
    ) -> None:
        """Use the app's ``admin`` settings: the secret (unless the admin was given
        its own), the theme (unless it was given one), the staging directory
        (unless it was given one) and the session and password rules of its own
        users."""
        if self.users is not None and settings is not None:
            self.users.bind(settings)
        if settings is not None and settings.theme and not self._theme_given:
            self.use_theme(settings.theme, "the admin.theme setting")
            self._theme_from_settings = True
        if settings is not None and settings.stage_dir and not self._stage_given:
            self.staging, self.outcomes = open_stores(
                settings.stage_dir,
                settings.stage_max_entries,
                settings.stage_max_bytes,
            )
        if self._csrf is not None:
            return
        if settings is None or settings.secret is None:
            raise RegistrationError(no_secret_message(env_prefix))
        self._csrf = Csrf(settings.secret, self.cookie_name(CSRF_COOKIE))

    @property
    def prefix(self) -> str:
        """Where the admin lives under its ``Mount``: nothing when the admin is
        mounted and names no prefix, ``/admin`` when it is included as it is."""
        if self._served is not None:
            return self._served
        if self._prefix is not None:
            return self._prefix
        return "" if self.mount else "/admin"

    def bind_timezone(self, timezone: tzinfo) -> None:
        """Use the including app's timezone; reject conflicting app bindings."""
        if self._bound_timezone is not None and str(self._bound_timezone) != str(
            timezone
        ):
            raise RegistrationError(
                "an Admin instance cannot be shared by apps with different timezones"
            )
        self._bound_timezone = timezone
        self.timezone = timezone
        self.parts.timezone = timezone

    @overload
    def register[A: type[ModelAdmin[Any]]](
        self, target: A, /, *, slug: str | None = None
    ) -> A: ...
    @overload
    def register[M: Model](
        self,
        target: type[M],
        admin: type[ModelAdmin[M]] | None = None,
        *,
        slug: str | None = None,
    ) -> type[M]: ...
    def register(
        self,
        target: Any,
        admin: Any = None,
        *,
        slug: str | None = None,
    ) -> Any:
        """Add a model to the admin and return ``target``, so it also decorates.

            site = Admin(access=editors, secret=secret)

            @site.register
            class PostAdmin(ModelAdmin, model=Post): ...   # a customised admin

            site.register(User)                            # the default admin

        ``register(Post, PostAdmin, slug="posts")`` is the older two-argument form."""
        if isinstance(target, type) and issubclass(target, ModelAdmin):
            model = getattr(target, "model", None)
            if model is None:
                raise RegistrationError(
                    f"admin: {target.__name__} names no model; write "
                    f"class {target.__name__}(ModelAdmin, model=YourModel)"
                )
            self.attach(model, target, slug or target.slug or None)
        else:
            self.attach(target, admin, slug)
        return target

    def _check_param_names(self, parsed: ParsedPath) -> None:
        """Reject differing parameter names at the same trie position early."""
        for index, seg in enumerate(parsed.segments):
            if seg.startswith("{") and seg.endswith("}"):
                prefix = (*parsed.shape[:index], "{}")
                name = seg[1:-1]
                existing = self._param_names.get(prefix)
                if existing is not None and existing != name:
                    raise RegistrationError(
                        f"admin: path parameter {{{name}}} in {parsed.template!r} "
                        f"conflicts with existing parameter {{{existing}}}"
                    )
        for index, seg in enumerate(parsed.segments):
            if seg.startswith("{") and seg.endswith("}"):
                prefix = (*parsed.shape[:index], "{}")
                self._param_names.setdefault(prefix, seg[1:-1])

    def page[F: Callable[..., Awaitable[Any]]](  # noqa: PLR0913 - keyword-only options
        self,
        path: str,
        *,
        title: str,
        nav_group: str | None = None,
        icon: str = "file-text",
        permission: str | Sequence[str] | None = None,
        form: type[Schema] | None = None,
        notices: Mapping[str, str] | None = None,
        atomic: bool = True,
    ) -> Callable[[F], F]:
        """Add a page inside the admin and return the handler, so it decorates:

            @site.page("/user-lookup", title="User lookup", nav_group="Support")
            async def user_lookup(page: PageRequest[None]) -> Page:
                return Page(Text("Find a customer."))

        It is served at ``<admin>/user-lookup`` behind the admin's sign-in, the
        page's grant (or ``permission=``) and the admin's security headers; a form
        (``form=`` a ``Schema``) is POSTed with the admin's CSRF check. Nested paths
        such as ``"/teams-support/{team_id}"`` are supported with typed parameters
        (``UUID``, ``int``, ``str``). The handler returns content blocks, a
        ``Redirect``, or a ``Download``."""

        def decorate(handler: F) -> F:
            parsed = parse_admin_path(path, RESERVED, self.models)
            if self._served is not None:
                raise RegistrationError(
                    f"admin: page {parsed.key} was added after the admin was included; "
                    "declare pages before including the admin"
                )
            if parsed.key in self.pages or ("GET", parsed.shape) in self._custom_shapes:
                raise RegistrationError(
                    f"admin: invalid or duplicate slug {parsed.key!r}"
                )
            spec = build_spec(
                parsed,
                handler,
                title=title,
                nav_group=nav_group,
                icon=icon,
                permission=permission,
                form=form,
                notices=notices,
                atomic=atomic,
            )
            if spec.form is not None and ("POST", parsed.shape) in self._custom_shapes:
                raise RegistrationError(
                    f"admin: duplicate POST route for {parsed.template!r}"
                )
            self._check_param_names(parsed)
            self.pages[spec.key] = spec
            self._custom_shapes.add(("GET", parsed.shape))
            if spec.form is not None:
                self._custom_shapes.add(("POST", parsed.shape))
            return handler

        return decorate

    def detail[M: Model](
        self, model: type[M], *, slug: str | None = None
    ) -> Callable[[type[DetailPage[M]]], type[DetailPage[M]]]:
        """Add a read-only page for one row of ``model`` and return the class:

            @site.detail(Post)
            class PostPage(DetailPage[Post]):
                def fields(self, post: Post, /) -> Mapping[str, object]:
                    return {"Title": post.title}

        Served at ``<admin>/<slug>-detail/{key}`` to who may view the model.
        Register the model first; pass ``slug=`` when it is registered more than
        once."""

        def decorate(cls: type[DetailPage[M]]) -> type[DetailPage[M]]:
            try:
                name, _ = find_registration(self.models, model, slug)
            except LookupError as error:
                raise RegistrationError(
                    f"{error}; register a model before its detail page"
                ) from None
            check_detail_class(cls, model)
            root = f"{name}-detail"
            # With Admin(access=...) there are no grants: the model's can() decides,
            # in page.row, as it does for the list.
            permission = f"{name}:view" if self.users is not None else None
            self.page(
                f"/{root}/{{key}}",
                title=cls.title or model.__name__,
                permission=permission,
            )(detail_handler(cls, model, name))
            cls.root = root
            return cls

        return decorate

    def action[F: Callable[..., Awaitable[Any]]](
        self,
        path: str,
        *,
        permission: str | Sequence[str] | None = None,
        form: type[Schema] | None = None,
        notices: Mapping[str, str] | None = None,
        atomic: bool = True,
        audit: str | None = None,
        confirm: ConfirmText[Any] = "",
    ) -> Callable[[F], F]:
        """Add a POST-only mutating action inside the admin, with permission checks,
        CSRF validation, typed path parameters, an atomic transaction, and optional
        transactional audit logging. ``confirm`` asks first, with a fixed text or
        with the ``Confirmation`` a function of a ``ConfirmContext`` builds."""

        def decorate(handler: F) -> F:
            parsed = parse_admin_path(path, RESERVED, self.models)
            if self._served is not None:
                raise RegistrationError(
                    f"admin: action {parsed.key} was added after the admin was "
                    "included; declare actions before including the admin"
                )
            if (
                parsed.key in self.actions
                or ("POST", parsed.shape) in self._custom_shapes
            ):
                raise RegistrationError(
                    f"admin: invalid or duplicate action {parsed.template!r}"
                )
            spec = build_action_spec(
                parsed,
                handler,
                permission=permission,
                form=form,
                notices=notices,
                atomic=atomic,
                audit=audit,
                confirm=confirm,
            )
            self._check_param_names(parsed)
            self.actions[spec.key] = spec
            self._custom_shapes.add(("POST", parsed.shape))
            return handler

        return decorate

    def refuse_own_tables(self, model: type[Model], admin: object) -> None:
        """The admin's own account tables are managed by the Users section only: a
        plain model admin would show the password hash and let a grant holder edit
        who is a superuser."""
        plain = not (isinstance(admin, type) and issubclass(admin, UserAdmin))
        if self.users is not None and model in ADMIN_TABLES and plain:
            raise RegistrationError(
                f"admin: {model.__name__} holds the admin's own accounts; it is "
                "managed by the Users section, not registered as a model"
            )

    def admin[A: type[ModelAdmin[Any]]](
        self, model: type[Model], *, slug: str | None = None
    ) -> Callable[[A], A]:
        """Decorate a ``ModelAdmin`` class that does not name its model:

            @site.admin(Post)
            class PostAdmin(ModelAdmin):
                columns = ("title", "published")

        The class may also say ``model=Post`` itself; naming two different models
        is a ``RegistrationError``."""

        def decorate(cls: A) -> A:
            if not (isinstance(cls, type) and issubclass(cls, ModelAdmin)):
                raise RegistrationError(
                    "admin: @site.admin(Model) decorates a ModelAdmin class"
                )
            declared = getattr(cls, "model", None)
            if declared is not None and declared is not model:
                raise RegistrationError(
                    f"admin: {cls.__name__} is for {declared.__name__}, "
                    f"not {model.__name__}"
                )
            cls.model = model  # type: ignore[misc]
            self.attach(model, cls, slug or getattr(cls, "slug", None) or None)
            return cls

        return decorate

    def attach[M: Model](
        self,
        model: type[M],
        admin: type[ModelAdmin[M]] | None,
        slug: str | None,
    ) -> None:
        if model.__abstract__:
            raise RegistrationError(
                f"admin: {model.__name__} is abstract; register a model with a table"
            )
        model.check_table()
        self.refuse_own_tables(model, admin)
        for existing in self.models.values():
            if existing.model is not model and table_names_conflict(
                existing.model, model
            ):
                raise RegistrationError(
                    f"admin: models {existing.model.__module__}."
                    f"{existing.model.__qualname__} and {model.__module__}."
                    f"{model.__qualname__} have conflicting table names "
                    f"{existing.model.__table__!r} and {model.__table__!r}"
                )
        name = slug or model.__table__.replace("_", "-").lower()
        if (
            not SLUG.fullmatch(name)
            or name in RESERVED
            or name in self.models
            or any(spec.root == name for spec in self.pages.values())
            or any(spec.root == name for spec in self.actions.values())
        ):
            raise RegistrationError(f"admin: invalid or duplicate slug {name!r}")
        declared = getattr(admin, "model", None)
        if declared is not None and declared is not model:
            raise RegistrationError(
                f"admin: {getattr(admin, '__name__', 'the admin class')} is for "
                f"{declared.__name__}, not {model.__name__}"
            )
        instance = (admin or ModelAdmin)()
        instance.model = model
        instance.site = self
        size = self.per_page if instance.per_page is None else instance.per_page
        check_per_page(size, type(instance).__name__, RegistrationError)
        instance.per_page = size  # type: ignore[misc]
        if instance.show_count is None:
            instance.show_count = self.show_count  # type: ignore[misc]
        instance.validate_config(name)
        if self.users is not None:
            instance.can = granted(name, instance.can)  # type: ignore[method-assign, assignment]
        self.models[name] = instance

    def holds_no_connection(self, name: str) -> bool:
        """Routes that may hash a password take no route-wide transaction, so no
        connection waits on Argon2; their writes open their own, short one."""
        if name in HASHING_VIEWS:
            return True
        return self.users is not None and name in {"add_submit", "edit_submit"}

    def api(self) -> type[API]:
        """The ``API`` class to ``include`` in the application."""
        self.add_user_admin()
        self.check_dashboard()
        self.check_autocomplete_fields()
        self.check_pages()
        self.check_actions()
        self._served = self.prefix  # links must match the routes built below
        namespace: dict[str, Any] = {
            "admin": self,
            "hide_from_docs": True,
            "response_headers": SECURITY_HEADERS,
        }
        for name, method, path, write in ROUTES:
            if name in AUTH_VIEWS and self.users is None:
                continue
            declare = RouteDeclaration(
                method,
                self.route_path(path, asset=name in ASSETS),
                self.route_options(name, write),
            )
            view = clone(VIEWS[name], name)
            if name == "theme_asset":
                setattr(view, THEME_ASSETS_ATTR, True)  # its tail names a theme asset
            if self.trailing_slash and path == "/" and not self.prefix:
                setattr(view, KEEP_TRAILING_SLASH_ATTR, True)
            namespace[name] = declare(view)
            if self.trailing_slash and method == "GET" and name not in ASSETS:
                self.declare_slash_redirect(
                    namespace,
                    f"{name}_slash",
                    path,
                    tuple(PARAM_NAME.findall(path)),
                )
        self.declare_pages(namespace)
        self.declare_actions(namespace)
        namespace["bind_mount"] = staticmethod(self.bind_mount)
        # With trailing slashes each route names the admin's prefix itself: a
        # ``"/"`` route would join to the bare prefix, not to ``<prefix>/``.
        keywords: dict[str, object] = {
            "path": "" if self.trailing_slash else self.prefix
        }
        if self.implicit_head is not None:
            keywords["head"] = self.implicit_head
        return types.new_class(
            "AdminSite", (API,), keywords, lambda ns: ns.update(namespace)
        )

    def add_user_admin(self) -> None:
        """Register the Users section last, after the application's own models."""
        if (
            self.users is not None
            and self.manage_users
            and not any(isinstance(each, UserAdmin) for each in self.models.values())
        ):
            self.register(UserAdmin)

    def check_dashboard(self) -> None:
        for slug in self.dashboard:
            if slug not in self.models:
                raise RegistrationError(
                    f"admin: dashboard names unknown model {slug!r}"
                )

    def check_autocomplete_fields(self) -> None:
        for slug, entry in self.models.items():
            entry.validate_autocomplete_targets(slug, self.models)
            entry.validate_filter_targets(slug, self.models)

    def check_pages(self) -> None:
        if self.users is not None:
            for spec in self.pages.values():
                check_permission(spec, self.models, self.pages)

    def check_actions(self) -> None:
        takes_files = any(spec.files for spec in self.actions.values())
        form = self.templates.overrides.get("form")
        if takes_files and form and ("enctype", True) not in placeholders(form):
            raise RegistrationError(
                "admin: the custom form.html needs {{{ enctype }}} inside its "
                "<form> tag for an action that takes a file"
            )
        for spec in self.actions.values():
            if spec.audit is not None and self.audit is None:
                raise RegistrationError(
                    f"admin: action {spec.path} declares audit={spec.audit!r} "
                    "without Admin(audit=...)"
                )
            if self.users is not None:
                if spec.permissions is None:
                    raise RegistrationError(
                        f"admin: action {spec.path} must declare permission= "
                        "when using admin users"
                    )
                check_permissions(
                    spec.permissions,
                    f"admin: action {spec.path} ",
                    self.models,
                    self.pages,
                )

    def declare_slash_redirect(
        self,
        namespace: dict[str, Any],
        name: str,
        path: str,
        param_names: tuple[str, ...],
    ) -> None:
        """Register a 308 redirect from the slashless GET path to its trailing-slash
        canonical URL (skipped for the root ``/`` of an unmounted prefixless admin)."""
        if path == "/" and not self.base:
            return
        bare = self.bare_route_path(path)
        options = Options(access=None, atomic=False, renderers=None)
        namespace[name] = RouteDeclaration("GET", bare, options)(
            clone(slash_redirect_view(param_names), name)
        )

    def declare_pages(self, namespace: dict[str, Any]) -> None:
        """One GET route per page, and a POST twin for a page with a form."""
        for index, spec in enumerate(self.pages.values()):
            suffix = re.sub(r"[^a-zA-Z0-9_]", "_", spec.root)
            name = f"page_{index}_{suffix}"
            reading = Options(access=self.access, renderers=[HTMLRenderer()])
            path = self.route_path(spec.path)
            namespace[name] = RouteDeclaration("GET", path, reading)(
                clone(page_view(spec.key, spec.params, submit=False), name)
            )
            if self.trailing_slash:
                self.declare_slash_redirect(
                    namespace, f"{name}_slash", spec.path, spec.params
                )
            if spec.form is not None:
                writing = Options(
                    access=self.access,
                    atomic=False,
                    parsers=[FormParser()],
                    renderers=[HTMLRenderer()],
                )
                namespace[name + "_submit"] = RouteDeclaration("POST", path, writing)(
                    clone(
                        page_view(spec.key, spec.params, submit=True),
                        name + "_submit",
                    )
                )

    def declare_actions(self, namespace: dict[str, Any]) -> None:
        """One POST route per ``@site.action``."""
        for index, spec in enumerate(self.actions.values()):
            suffix = re.sub(r"[^a-zA-Z0-9_]", "_", spec.root)
            name = f"action_{index}_{suffix}"
            parsers: list[Parser] = [FormParser()]
            if spec.files:
                # The body limit bounds a part; ``File(max_bytes=)`` is checked
                # afterwards, so an oversize file is an error on its field.
                parsers.append(MultiPartParser(max_part_bytes=MAX_BODY_LIMIT))
            writing = Options(
                access=self.access,
                atomic=False,
                parsers=parsers,
                renderers=[HTMLRenderer()],
            )
            path = self.route_path(spec.path)
            namespace[name] = RouteDeclaration("POST", path, writing)(
                clone(action_view(spec.key, spec.params), name)
            )

    def route_options(self, name: str, write: bool) -> Options:
        """The options of one admin view: public views name no access policy, and
        the views that hash a password take the sign-in rate limit."""
        public = name in PUBLIC_VIEWS
        limited = name in HASHING_VIEWS and self.users is not None
        return Options(
            access=None if public else self.access,
            atomic=write and not self.holds_no_connection(name),
            parsers=[FormParser()] if write else None,
            renderers=None if public and name in ASSETS else [HTMLRenderer()],
            rate_limit=self.users.login_limit if limited and self.users else None,
        )

    def route_path(self, path: str, *, asset: bool = False) -> str:
        """The template of one admin route on its ``API`` class. With
        ``trailing_slash=True`` it holds the admin's prefix and, unless it serves a
        static file, ends in ``/``."""
        if not self.trailing_slash:
            return path
        if asset:
            return self.prefix + path
        return self.prefix + path.rstrip("/") + "/"

    def bare_route_path(self, path: str) -> str:
        """The slashless twin of an admin route when ``trailing_slash=True``."""
        if path == "/":
            return self.prefix or "/"
        return self.prefix + path.rstrip("/")

    @property
    def base(self) -> str:
        """The path the admin is reachable at: its own prefix under any ``Mount``."""
        return self.mount + self.prefix

    def href(self, path: str = "") -> str:
        """The URL of the admin page at ``path`` (``"/login"``, or ``""`` for the
        overview), ending in ``/`` when ``trailing_slash=True``."""
        found = self.base + path
        if self.trailing_slash and not found.endswith("/"):
            found += "/"
        return found or "/"

    def bind_mount(self, mount: str) -> None:
        """Called by ``Hinoki.include`` with the prefix of the ``Mount`` around the
        admin, so generated links, assets and the CSRF cookie path match the routes."""
        self.mount = mount


def granted(
    slug: str, inner: Callable[..., bool]
) -> Callable[[Caller[Any], str, Any], bool]:
    """``ModelAdmin.can`` limited to what the user's grants allow, whatever the
    admin class's own ``can`` says: an override cannot widen a grant. An action
    that is not view/add/change/delete (a bulk action) needs ``change``."""

    def can(principal: Caller[Any], action: str, row: Any = None) -> bool:
        needed = action if action in ACTIONS else "change"
        held = principal.permissions
        return (EVERYTHING in held or f"{slug}:{needed}" in held) and inner(
            principal, action, row
        )

    return can


def digest(data: bytes) -> str:
    import hashlib  # noqa: PLC0415 - tiny helper, keeps the import list short

    return hashlib.sha256(data).hexdigest()[:10]


def default_role(principal: Caller[Any]) -> str:
    return ", ".join(sorted(principal.permissions)) or "Signed in"
