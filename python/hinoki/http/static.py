"""Serve a directory of files: ``http.Static("/static", HERE / "static")``.

The mount is an ordinary route, ``GET {prefix}/{*path}`` (``HEAD`` too), so the
host check, the security headers, the request id, CORS and ``access=`` apply
as on any action. The files served are a manifest built in Rust when each
worker starts (``core.StaticManifest``): a request is an exact lookup in it, so
no request path ever reaches the file system. ``core.static_answer`` then opens
the file and answers the conditional request; the bytes are sent by the server
as a ``File`` answer and never read whole into memory.
"""

from __future__ import annotations

import os
import threading
import types
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from hinoki import core
from hinoki.api import API
from hinoki.errors import RegistrationError
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.http.stream import File
from hinoki.routing import STATIC_ATTR, Options, RouteDeclaration
from hinoki.runtime.executor import ExecutorSaturated
from hinoki.runtime.responses import HTTPError

if TYPE_CHECKING:
    from hinoki.access import Access

PUBLIC_REASON = "files of a static directory, served to anyone"
TAIL = "path"
REFUSED_PREFIX = frozenset("{}*%?#\\")


def check_prefix(prefix: object) -> str:
    """A literal ASCII path that starts with ``/`` and does not end with one."""
    if (
        not isinstance(prefix, str)
        or not prefix.startswith("/")
        or prefix.endswith("/")
        or "//" in prefix
        or not prefix.isascii()
        or any(char in REFUSED_PREFIX or char.isspace() for char in prefix)
    ):
        raise ValueError(
            "Static prefix must be a literal ASCII path that starts with '/' "
            f"and does not end with one (and is not '/'), got {prefix!r}"
        )
    return prefix


def class_name(path: str) -> str:
    """A class name that tells mounts apart: ``/a/static`` -> ``Static_a_static``."""
    return "Static" + "".join(
        char if char.isalnum() else "_" if char == "/" else f"x{ord(char):02x}"
        for char in path
    )


class Static:
    """Serve the files under ``directory`` at ``prefix``: GET and HEAD only, no
    listing.

    ```python
    static = http.Static("/static", HERE / "static")
    app = Hinoki(include=[static, routes])
    ```

    ``directory`` is absolute or relative to the working directory; it is only
    recorded here and walked when each worker starts. New files need a restart;
    a file edited or removed after startup is served as it is then (or ``404``).
    Never point it at a directory that anyone other than the deployer can write
    to: an HTML file served from the application's own origin can run script
    with its cookies (SVG and XML files are sent with a sandboxing policy).
    ``access`` protects the mount like any action, and its answers are cached
    ``private``; ``None`` makes it public.
    """

    def __init__(
        self,
        prefix: str,
        directory: str | os.PathLike[str],
        *,
        access: Access | None = None,
    ) -> None:
        self.prefix = check_prefix(prefix)
        self.directory = os.fspath(directory)
        self.access = access
        self.mount: str | None = None
        # Where it was declared, for errors: "" in Python, else the manifest table.
        self.origin = ""
        self._manifest: core.StaticManifest | None = None
        self._api: type[API] | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"http.Static({self.served!r}, {self.directory!r})"

    @property
    def served(self) -> str:
        """The mounted prefix: the ``Mount`` around it, then its own."""
        return (self.mount or "") + self.prefix

    def bind_mount(self, mount: str) -> None:
        """Called by ``Hinoki.include`` with the prefix of the ``Mount`` around it."""
        if "{" in mount:
            raise RegistrationError(
                f"{self!r}: a Static mount cannot sit under a path parameter ({mount})"
            )
        if self.mount is not None and self.mount != mount:
            raise RegistrationError(
                f"{self!r} is already included under {self.mount or '/'}; "
                "use one Static per mount"
            )
        self.mount = mount

    def api(self) -> type[API]:
        """The hidden ``API`` class with the mount's one action."""
        if self._api is None:
            options = Options(
                access=self.access,
                access_explicit=True,
                public_reason=None if self.access is not None else PUBLIC_REASON,
                atomic=False,
                head=True,
            )
            static = self

            async def serve(_api: API, request: Request, path: str) -> File | Response:
                """The file ``path`` names in the manifest, or the normal ``404``."""
                return await static.answer(request, path)

            setattr(serve, STATIC_ATTR, self)  # the marker names the mount
            namespace: dict[str, Any] = {
                "hide_from_docs": True,
                "serve": RouteDeclaration("GET", f"/{{*{TAIL}}}", options)(serve),
            }
            self._api = types.new_class(
                class_name(self.served),
                (API,),
                {"path": self.prefix},
                lambda ns: ns.update(namespace),
            )
            self._api.__module__ = __name__
        return self._api

    def prepare(self) -> None:
        """Walk the directory once per process; a directory that cannot be served
        stops startup with an error naming the mount."""
        with self._lock:
            if self._manifest is not None:
                return
            try:
                self._manifest = core.StaticManifest(self.directory)
            except core.StaticDirectoryError as exc:
                raise RegistrationError(f"{self!r}: {exc}") from exc

    @property
    def manifest(self) -> core.StaticManifest:
        if self._manifest is None:
            raise RuntimeError(
                f"{self!r} has not started: its files are read when the "
                "application starts"
            )
        return self._manifest

    def url(self, name: str) -> str:
        """``"/static/app.css?v=<token>"``: the mounted URL of a served file.

        ``LookupError`` for a name that is not served, ``RuntimeError`` before
        the application has started. The token is the file's validator when
        the application started; a request whose ``v`` no longer matches is
        revalidated, never served stale.
        """
        token = self.manifest.token(name)
        if token is None:
            raise LookupError(f"{self!r} serves no file named {name!r}")
        return f"{self.served}/{quote(name, safe='/')}?v={token}"

    async def answer(self, request: Request, path: str) -> File | Response:
        """The answer for one request, from Rust's lookup and conditional rules."""
        manifest = self.manifest
        status, headers, real = await manifest_lookup(
            manifest, request, path, private=self.access is not None
        )
        if status == HTTPStatus.NOT_MODIFIED:
            return Response(status, b"", headers)
        if real is None:
            raise HTTPError(HTTPStatus.NOT_FOUND, "not_found")
        kind, rest = content_type(headers)
        return File(real, root=manifest.root, content_type=kind, headers=rest)


async def manifest_lookup(
    manifest: core.StaticManifest, request: Request, path: str, *, private: bool
) -> tuple[int, list[tuple[str, str]], str | None]:
    """Rust's lookup and conditional rules for ``path`` in ``manifest``."""
    try:
        return await core.static_answer(
            manifest,
            path,
            request.method,
            request.headers.get("if-none-match"),
            request.headers.get("if-modified-since"),
            request.GET.get("v"),
            private=private,
        )
    except core.FileLookupBusy as exc:
        raise ExecutorSaturated("every static file place is taken") from exc


def content_type(headers: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """The ``content-type`` of a found file's headers and the other headers."""
    kind = next(value for name, value in headers if name == "content-type")
    return kind, [(name, value) for name, value in headers if name != "content-type"]


__all__ = ["Static"]
