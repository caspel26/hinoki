"""Admin actions, nested path binding, safe downloads, and transactional audit."""

from __future__ import annotations

import dataclasses
import inspect
import keyword
import math
import re
import types
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID

from hinoki.admin.confirm import (
    FAILED,
    Confirmation,
    ConfirmContext,
    ConfirmText,
    resolve,
)
from hinoki.admin.csrf import (
    CONFIRM_EXPIRED,
    CONFIRM_INVALID,
    CONFIRM_USED,
    csrf_nonce,
)
from hinoki.admin.csrf import (
    CONFIRM_FIELD as CONFIRMED_FIELD,
)
from hinoki.admin.csrf import (
    FIELD as CSRF_FIELD,
)
from hinoki.admin.forms import TEXT_KINDS, FormField, label_of
from hinoki.admin.modeladmin import OutOfScope
from hinoki.admin.outcomes import OUTCOME_PREFIX, ActionOutcome
from hinoki.admin.parts import Refusal, Tone
from hinoki.admin.site import (
    INT_MAX,
    INT_MIN,
    REFUSALS,
    Site,
    refusal_message,
    safe_admin_path,
)
from hinoki.admin.templates import Raw, escape
from hinoki.admin.uploads import FileParam, file_params, read_uploads
from hinoki.admin.users.service import ACTIONS
from hinoki.auth import Caller
from hinoki.db import Deadlock
from hinoki.errors import NotFound, RegistrationError, ValidationError
from hinoki.handlerhints import hints_of, signature_of
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.orm import Model, QuerySet, current_database
from hinoki.runtime.binding import to_int, to_uuid
from hinoki.schema import Schema
from hinoki.schema.spec import FieldSpec
from hinoki.ui.blocks import Block
from hinoki.utils import utc_now

SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
EXPIRED = "The form expired or is invalid. Reload and try again."
MAX_SLUG = 80  # the width of ``AdminGrant.model``, where a page's grant is stored
MAX_TEXT_INPUT = 200  # a longer ``str`` field becomes a textarea
NOTICE_CODE = re.compile(r"[a-z0-9-]+")
FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
CHARSET_RE = re.compile(r"[A-Za-z0-9._-]{1,40}")
RESERVED_PARAM_NAMES = frozenset({"self", "request", "principal", "page", "action"})
SUPPORTED_PATH_TYPES: tuple[type[Any], ...] = (UUID, int, str)
SAFE_DOWNLOAD_MEDIA_TYPES = frozenset(
    {
        "text/csv",
        "text/plain",
        "text/tab-separated-values",
        "application/json",
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/octet-stream",
    }
)
SCHEMA_KINDS = {
    "int": "number",
    "float": "number",
    "decimal": "decimal",
    "bool": "checkbox",
    "date": "date",
    "uuid": "uuid",
    "secret": "password",
}
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MAX_ACTION_NAME = 120
_MAX_ACTION_CONFIRMATION = 240
CHOOSABLE = ("str", "int", "uuid")
# Posted by ``page.action_form``: a refused submission is shown as the form again.
FORM_FIELD = "_form"
# Posted by a button that asks first; underscores keep them off schema fields.
CONFIRM_FIELD = "_confirm"
LABEL_FIELD = "_label"
TONE_FIELD = "_tone"
STAGE_FIELD = "_stage"
CANCEL_FIELD = "_cancel"
RESERVED_FIELDS = (
    CSRF_FIELD,
    CONFIRMED_FIELD,
    CONFIRM_FIELD,
    LABEL_FIELD,
    TONE_FIELD,
    FORM_FIELD,
    STAGE_FIELD,
    CANCEL_FIELD,
)
_MAX_ACTOR = 200
_MAX_TARGET_TYPE = 80
_MAX_TARGET_ID = 128
_MAX_SUMMARY = 500
_MAX_META_KEY = 80


class FormError(Exception):
    """Raised by a page or action handler to refuse a submitted form with one
    message per field (``""`` is a message for the whole form). Writes are rolled
    back (unless ``atomic=False``)."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = dict(errors)


@dataclasses.dataclass(frozen=True, slots=True)
class Redirect:
    """Answer ``303`` back to the current page (or to ``to=`` inside the admin),
    optionally with a notice declared in ``notices=`` and extra query parameters.
    ``tone`` colours the notice; it is green without one."""

    notice: str | None = None
    query: Mapping[str, str] | None = None
    to: str | None = None
    tone: Tone | None = None
    outcome: ActionOutcome | None = None

    def __post_init__(self) -> None:
        if self.outcome is not None and self.notice is not None:
            raise ValueError("Redirect takes a notice or an outcome, not both")


def outcome_done(site: Site, outcome: ActionOutcome) -> str:
    """Keep ``outcome`` for the signed-in account; the ``done`` value naming it."""
    return OUTCOME_PREFIX + site.admin.outcomes.put(site.principal.id, outcome)


MAX_CHOICES = 500


@dataclasses.dataclass(frozen=True, slots=True)
class Choices:
    """Fills a form field's select: ``Annotated[UUID, admin.Choices(loader)]``,
    where ``async loader(principal)`` returns ``(value, label)`` pairs. A posted
    value the loader does not return is refused."""

    load: Callable[[Caller[Any]], Awaitable[Sequence[tuple[object, str]]]]


def done_code(source: str, key: str, notice: str, tone: Tone | None) -> str:
    """The ``done`` query value that names a declared notice and its tone."""
    code = f"{source}:{key}:{notice}"
    return code if tone is None else f"{code}:{Tone(tone)}"


@dataclasses.dataclass(frozen=True, slots=True)
class Download:
    """A safe file download returned by an admin page handler.

    Only non-active media types (such as ``text/csv`` or ``application/pdf``)
    and safe filenames without path separators or quotes are accepted; the
    response always carries ``Content-Disposition: attachment`` and the admin's
    security headers."""

    content: bytes | str
    filename: str
    media_type: str = "text/csv; charset=utf-8"

    def __post_init__(self) -> None:
        if not isinstance(self.content, (bytes, str)):
            raise TypeError("Download content must be bytes or str")
        validate_filename(self.filename)
        validate_media_type(self.media_type)


def validate_filename(filename: str) -> None:
    if (
        not isinstance(filename, str)
        or not FILENAME_RE.fullmatch(filename)
        or ".." in filename
    ):
        raise ValueError(
            "Download filename must be 1-200 safe characters [A-Za-z0-9._-] "
            f"without '..', got {filename!r}"
        )


def validate_media_type(media_type: str) -> None:
    if not isinstance(media_type, str) or _CONTROL_CHARS.search(media_type):
        raise ValueError(f"Download media_type is invalid: {media_type!r}")
    parts = [part.strip() for part in media_type.split(";")]
    base = parts[0].lower()
    if base not in SAFE_DOWNLOAD_MEDIA_TYPES:
        raise ValueError(
            f"Download media_type {base!r} is not in the allowed safe download types"
        )
    if len(parts) > 2:  # noqa: PLR2004 - at most one optional charset parameter
        raise ValueError(
            f"Download media_type only allows one charset parameter, got {media_type!r}"
        )
    if len(parts) == 2:  # noqa: PLR2004 - single optional charset parameter
        key, sep, val = parts[1].partition("=")
        if (
            sep != "="
            or key.strip().lower() != "charset"
            or not CHARSET_RE.fullmatch(val.strip())
        ):
            raise ValueError(
                f"Download media_type only allows a charset parameter, "
                f"got {media_type!r}"
            )


def download_response(site: Site, result: Download) -> Response:
    """Build an attachment response with the admin's security headers."""
    from hinoki.admin.site import SECURITY_HEADERS  # noqa: PLC0415 - avoid cycle at import

    raw = (
        result.content.encode("utf-8")
        if isinstance(result.content, str)
        else result.content
    )
    headers = [
        *SECURITY_HEADERS,
        ("content-disposition", f'attachment; filename="{result.filename}"'),
    ]
    if site.fresh:
        from hinoki.admin.csrf import cookie_header  # noqa: PLC0415 - local helper

        headers.append(
            cookie_header(
                site.request,
                site.token,
                site.admin.base,
                secure=site.admin.secure_cookies,
                name=site.admin.csrf.cookie,
            )
        )
    return Response(200, raw, headers, result.media_type)


type AuditMetadataValue = str | int | float | bool | None


def _check_non_empty_text(value: str, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"AuditEntry.{label} must be non-empty text without NUL")
    if len(value) > limit:
        raise ValueError(f"AuditEntry.{label} exceeds {limit} characters")
    return value


_MAX_META_KEYS = 32
_MAX_META_VALUE_LEN = 500


def _validate_meta_value(key: str, val: AuditMetadataValue) -> AuditMetadataValue:
    if val is None or isinstance(val, bool | int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"AuditEntry.metadata[{key!r}] float must be finite")
        return val
    if isinstance(val, str):
        if "\x00" in val or len(val) > _MAX_META_VALUE_LEN:
            raise ValueError(
                f"AuditEntry.metadata[{key!r}] string is invalid or exceeds "
                f"{_MAX_META_VALUE_LEN} characters"
            )
        return val
    raise TypeError(
        f"AuditEntry.metadata[{key!r}] must be a scalar "
        f"(str, int, float, bool, or None), not {type(val).__name__}"
    )


@dataclasses.dataclass(frozen=True, slots=True)
class AuditEntry:
    """A structured audit record staged by an ``@site.action`` handler and
    persisted by the admin's ``audit=`` sink inside the action's transaction."""

    action: str
    actor: str
    target_type: str
    target_id: str
    summary: str
    occurred_at: datetime
    metadata: Mapping[str, AuditMetadataValue] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_non_empty_text(self.action, "action", _MAX_ACTION_NAME)
        _check_non_empty_text(self.actor, "actor", _MAX_ACTOR)
        _check_non_empty_text(self.target_type, "target_type", _MAX_TARGET_TYPE)
        _check_non_empty_text(self.target_id, "target_id", _MAX_TARGET_ID)
        _check_non_empty_text(self.summary, "summary", _MAX_SUMMARY)
        if not isinstance(self.occurred_at, datetime):
            raise TypeError("AuditEntry.occurred_at must be a datetime")
        if self.occurred_at.tzinfo is None:
            raise ValueError("AuditEntry.occurred_at must be timezone-aware")
        if len(self.metadata) > _MAX_META_KEYS:
            raise ValueError(
                f"AuditEntry.metadata cannot have more than {_MAX_META_KEYS} keys"
            )
        clean: dict[str, AuditMetadataValue] = {}
        for key, val in self.metadata.items():
            _check_non_empty_text(key, "metadata key", _MAX_META_KEY)
            clean[key] = _validate_meta_value(key, val)
        object.__setattr__(self, "metadata", types.MappingProxyType(clean))


type AuditSink = Callable[[AuditEntry], Awaitable[None]]
# ``(target_type, target_id, limit)`` -> the newest entries for one row first.
type HistorySource = Callable[[str, str, int], Awaitable[Sequence[AuditEntry]]]


# -- path parsing and parameter binding -------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class ParsedPath:
    """A validated top-level or nested admin path template."""

    template: str
    root: str
    segments: tuple[str, ...]
    params: tuple[str, ...]
    nested: bool
    shape: tuple[str, ...]
    key: str


def _parse_segment(
    seg: str, path: str, seen_params: set[str]
) -> tuple[str, str | None]:
    if seg.startswith("{") and seg.endswith("}"):
        name = seg[1:-1]
        if (
            not name.isidentifier()
            or keyword.iskeyword(name)
            or name in RESERVED_PARAM_NAMES
        ):
            raise RegistrationError(
                f"admin: path {path!r} has an invalid parameter name {seg!r}"
            )
        if name in seen_params:
            raise RegistrationError(
                f"admin: path {path!r} repeats parameter {{{name}}}"
            )
        seen_params.add(name)
        return "{}", name
    if not SLUG.fullmatch(seg):
        raise RegistrationError(f"admin: path {path!r} has an invalid segment {seg!r}")
    return seg, None


def parse_admin_path(
    path: str, reserved: frozenset[str], models: Mapping[str, Any]
) -> ParsedPath:
    """Parse a custom page or action path template."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.endswith("/")
        or "\x00" in path
    ):
        raise RegistrationError(
            "admin: path must start with one segment like '/user-lookup' "
            f"that no model can use, got {path!r}"
        )
    segments = tuple(path[1:].split("/"))
    if not segments or any(not seg for seg in segments):
        raise RegistrationError(
            "admin: path must start with one segment like '/user-lookup' "
            f"that no model can use, got {path!r}"
        )
    root = segments[0]
    if not SLUG.fullmatch(root) or root in reserved:
        raise RegistrationError(
            "admin: path must start with one segment like '/user-lookup' "
            f"that no model can use, got {path!r}"
        )
    if len(root) > MAX_SLUG:
        raise RegistrationError(
            f"admin: page {root} slug is longer than {MAX_SLUG} characters"
        )
    if root in models:
        raise RegistrationError(f"admin: invalid or duplicate slug {root!r}")
    shape: list[str] = [root]
    params: list[str] = []
    seen: set[str] = set()
    for seg in segments[1:]:
        kind, param = _parse_segment(seg, path, seen)
        shape.append(kind)
        if param is not None:
            params.append(param)
    return ParsedPath(
        template=path,
        root=root,
        segments=segments,
        params=tuple(params),
        nested=len(segments) > 1,
        shape=tuple(shape),
        key=root if len(segments) == 1 else path[1:],
    )


def check_handler_params(
    handler: Callable[..., Any], params: tuple[str, ...], refuse: str
) -> tuple[tuple[str, type[Any]], ...]:
    """Verify every path parameter is present in ``handler`` with a supported type."""
    if not params:
        return ()
    target: Callable[..., Any] = (
        handler
        if inspect.isfunction(handler) or not callable(handler)
        else getattr(handler, "__call__", handler)  # noqa: B004 - inspect bound __call__
    )
    sig = signature_of(target)
    hints = hints_of(target)
    bound: list[tuple[str, type[Any]]] = []
    for name in params:
        param = sig.parameters.get(name)
        if param is None or param.kind not in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            raise RegistrationError(
                f"{refuse}handler must accept path parameter {name!r}"
            )
        hint = hints.get(name)
        if hint not in SUPPORTED_PATH_TYPES:
            raise RegistrationError(
                f"{refuse}path parameter {name!r} must be annotated as "
                "UUID, int, or str"
            )
        bound.append((name, hint))
    return tuple(bound)


_MISSING = object()


def parse_path_param(kind: type[Any], raw: str) -> Any:
    parsed: Any = _MISSING
    if "\x00" not in raw:
        try:
            if kind is UUID:
                parsed = to_uuid(raw)
            elif kind is int:
                value = to_int(raw)
                if INT_MIN <= value <= INT_MAX:
                    parsed = value
            elif raw not in {".", ".."}:
                parsed = raw
        except (ValueError, TypeError):
            parsed = _MISSING
    return parsed


def bind_path_params(
    param_types: tuple[tuple[str, type[Any]], ...], raw_params: Mapping[str, str]
) -> dict[str, Any] | None:
    """Parse raw path strings into typed values, or return ``None`` on mismatch."""
    bound: dict[str, Any] = {}
    for name, kind in param_types:
        parsed = parse_path_param(kind, raw_params.get(name, ""))
        if parsed is _MISSING:
            return None
        bound[name] = parsed
    return bound


def action_path(
    base: str,
    spec: ActionSpec,
    params: Mapping[str, object],
    *,
    slash: bool = False,
) -> str:
    """The URL of ``spec`` filled with ``params``, ending in ``/`` with ``slash``;
    a missing, unknown or malformed parameter is a ``TypeError``."""
    wanted = set(spec.params)
    if params.keys() != wanted:
        raise TypeError(
            f"admin action {spec.path} takes the path parameters {sorted(wanted)}: "
            f"missing {sorted(wanted - params.keys())}, "
            f"unknown {sorted(params.keys() - wanted)}"
        )
    raw = {name: str(value) for name, value in params.items()}
    for name, kind in spec.param_types:
        # An empty segment parses as a ``str`` but matches no route.
        if not raw[name] or parse_path_param(kind, raw[name]) is _MISSING:
            raise TypeError(
                f"admin action {spec.path}: {name}={params[name]!r} "
                f"is not a valid {kind.__name__}"
            )
    return render_concrete_path(base, spec.segments, raw, slash=slash)


def render_concrete_path(
    base: str,
    segments: tuple[str, ...],
    raw_params: Mapping[str, str],
    *,
    slash: bool = False,
) -> str:
    """Render the concrete URL path for a matched page or action, ending in ``/``
    with ``slash``."""
    rendered: list[str] = []
    for seg in segments:
        if seg.startswith("{") and seg.endswith("}"):
            rendered.append(quote(raw_params.get(seg[1:-1], ""), safe=""))
        else:
            rendered.append(quote(seg, safe=""))
    path = "/".join([base, *rendered]) or "/"
    return path + "/" if slash and not path.endswith("/") else path


# -- open-redirect protection ------------------------------------------------


def build_redirect_location(
    base: str,
    target: str,
    *,
    query: Mapping[str, str] | None = None,
    done: str = "",
) -> str:
    """Validate an internal admin redirect target and merge query/done parameters."""
    safe = safe_admin_path(base, target)
    if safe is None:
        raise ValueError(
            f"admin redirect target {target!r} must be a relative path inside the admin"
        )
    split = urlsplit(safe)
    pairs = [
        (k, v)
        for k, v in parse_qsl(split.query, keep_blank_values=False)
        if k != "done"
    ]
    if query:
        for k, v in query.items():
            if v:
                pairs.append((k, v))
    if done:
        pairs.append(("done", done))
    return urlunsplit(("", "", split.path, urlencode(pairs), ""))


# -- permissions, forms, notices ---------------------------------------------


def is_async(handler: object) -> bool:
    call = getattr(type(handler), "__call__", None)  # noqa: B004 - async callable instances
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(call)


def check_notices(refuse: str, notices: Mapping[str, str] | None) -> dict[str, str]:
    declared = dict(notices or {})
    for code, text in declared.items():
        if not NOTICE_CODE.fullmatch(code) or not isinstance(text, str) or not text:
            raise RegistrationError(
                refuse + f"notice {code!r} needs a code of [a-z0-9-] and non-empty text"
            )
    return declared


def normalize_permissions(
    permission: str | Sequence[str] | None, refuse: str
) -> tuple[str, ...] | None:
    if permission is None:
        return None
    if isinstance(permission, str):
        if not permission:
            raise RegistrationError(refuse + "permission must be non-empty text")
        return (permission,)
    if not isinstance(permission, Sequence) or not permission:
        raise RegistrationError(
            refuse
            + "permission must be non-empty text or a non-empty sequence of strings"
        )
    items: list[str] = []
    for item in permission:
        if not isinstance(item, str) or not item:
            raise RegistrationError(
                refuse + "permission entries must be non-empty text"
            )
        items.append(item)
    return tuple(items)


def check_permissions(
    permissions: tuple[str, ...] | None,
    refuse: str,
    models: Mapping[str, Any],
    pages: Mapping[str, Any],
) -> None:
    """With the admin's own users, every declared permission must name a grant
    the Users editor can hand out: an action on a model, or the ``view`` of a
    top-level page that holds its own grant."""
    if permissions is None:
        return
    for perm in permissions:
        slug, _, action = perm.rpartition(":")
        if slug in models:
            held = action in ACTIONS
        else:
            target = pages.get(slug)
            held = (
                target is not None
                and not target.nested
                and target.permissions is None
                and action == "view"
            )
        if not held:
            raise RegistrationError(
                f"{refuse}needs permission {perm!r}, which no grant can hold"
            )


def field_for(refuse: str, spec: FieldSpec) -> FormField:
    ftype = spec.ftype
    choices: tuple[tuple[str, str], ...] = ()
    select = False
    if ftype.enum_class is not None:
        kind, select = "text", True
        choices = tuple((str(m.value), m.name) for m in ftype.enum_class)
    elif ftype.kind == "str":
        limit = ftype.info.max_length
        kind = "text" if limit is not None and limit <= MAX_TEXT_INPUT else "textarea"
    elif ftype.kind in SCHEMA_KINDS:
        kind = SCHEMA_KINDS[ftype.kind]
    else:
        raise RegistrationError(
            f"{refuse}: field {spec.name!r} has a type admin page forms "
            f"do not support ({ftype.kind})"
        )
    return FormField(
        spec.wire_name,
        label_of(spec.wire_name),
        kind,
        spec.required,
        ftype.nullable,
        not spec.required,
        ftype.info.max_length,
        str,
        select=select,
        choices=choices,
    )


def fields_for_schema(refuse: str, form: type[Schema]) -> tuple[FormField, ...]:
    """The form fields of a ``Schema``; a type no admin control exists for is
    refused now, not when the page is first opened."""
    for spec in form.specs().values():
        if spec.wire_name in RESERVED_FIELDS:
            raise RegistrationError(
                f"{refuse}: field {spec.name!r} is named {spec.wire_name!r}, "
                "which the form posts itself; give it another name or an alias"
            )
    hints = typing.get_type_hints(form, include_extras=True)
    return tuple(
        with_loader(refuse, spec, field_for(refuse, spec), hints.get(spec.name))
        for spec in form.specs().values()
    )


def choices_marker(annotation: Any) -> Choices | None:
    """The ``Choices`` inside ``Annotated[...]``, also under ``| None``."""
    for item in getattr(annotation, "__metadata__", ()):
        if isinstance(item, Choices):
            return item
    found = (choices_marker(arg) for arg in typing.get_args(annotation))
    return next((marker for marker in found if marker is not None), None)


def with_loader(
    refuse: str, spec: FieldSpec, field: FormField, annotation: Any
) -> FormField:
    marker = choices_marker(annotation)
    if marker is None:
        return field
    refused = f"{refuse}: field {spec.name!r}: Choices "
    if spec.ftype.kind not in CHOOSABLE or spec.ftype.enum_class is not None:
        raise RegistrationError(refused + "needs a str, int or UUID field")
    if not is_async(marker.load):
        raise RegistrationError(refused + "needs an async loader")
    return dataclasses.replace(field, select=True, loader=marker.load)


async def load_choices(
    fields: tuple[FormField, ...], principal: Caller[Any]
) -> tuple[FormField, ...]:
    """``fields`` with the options of each loaded select."""
    loaded = []
    for field in fields:
        if field.loader is not None:
            found = await field.loader(principal)
            if len(found) > MAX_CHOICES:
                raise ValueError(
                    f"admin Choices for {field.name!r} returned {len(found)} "
                    f"options; the limit is {MAX_CHOICES}"
                )
            options = tuple((str(value), label) for value, label in found)
            field = dataclasses.replace(field, choices=options)  # noqa: PLW2901
        loaded.append(field)
    return tuple(loaded)


async def read_checked_form(
    form: type[Schema], fields: tuple[FormField, ...], site: Site
) -> tuple[Any, dict[str, str]]:
    """``read_form``, then every loaded select against what its loader offers
    this caller now."""
    data, errors = read_form(form, fields, site.request)
    if errors:
        return data, errors
    sent = {name: site.request.POST.get(name, "") for name in _loaded(fields)}
    errors = await unavailable_choices(fields, sent, site.principal)
    return (None, errors) if errors else (data, errors)


def _loaded(fields: tuple[FormField, ...]) -> list[str]:
    return [field.name for field in fields if field.loader is not None]


async def unavailable_choices(
    fields: tuple[FormField, ...], sent: Mapping[str, str], principal: Caller[Any]
) -> dict[str, str]:
    """A message for each loaded select whose posted value its loader no longer
    offers this caller."""
    errors: dict[str, str] = {}
    loaded = tuple(field for field in fields if field.loader is not None)
    for field in await load_choices(loaded, principal):
        value = sent.get(field.name, "")
        if value and value not in {offered for offered, _ in field.choices}:
            errors[field.name] = "That choice is not available."
    return errors


async def rebuild_staged_form(
    spec: ActionSpec, text: Mapping[str, list[str]], principal: Caller[Any]
) -> tuple[Any, dict[str, str]]:
    """The form a shared store staged as posted text, validated again here (it
    may be another worker) against the choices this caller has now."""
    assert spec.form is not None  # noqa: S101
    try:
        data = spec.form.validate_text(dict(text))
    except ValidationError as exc:
        return None, {"": "; ".join(d.message for d in exc.details)}
    sent = {name: (text.get(name) or [""])[0] for name in _loaded(spec.fields)}
    errors = await unavailable_choices(spec.fields, sent, principal)
    return (None, errors) if errors else (data, errors)


def schema_defaults(form: type[Schema] | None) -> dict[str, Any]:
    """The plain defaults of a schema by wire name; a ``default_factory`` is not run
    just to show a form."""
    if form is None:
        return {}
    wire = {name: spec.wire_name for name, spec in form.specs().items()}
    return {
        wire[item.name]: item.default
        for item in dataclasses.fields(form)  # type: ignore[arg-type]
        if item.default is not dataclasses.MISSING and item.name in wire
    }


def form_input(fields: tuple[FormField, ...], request: Request) -> dict[str, list[str]]:
    """The declared fields' posted text; an empty optional or non-text input counts
    as not given, so the schema default or its ``required`` error applies."""
    data: dict[str, list[str]] = {}
    for field in fields:
        if field.kind == "checkbox":
            data[field.name] = ["true" if field.name in request.POST else "false"]
            continue
        values = request.POST.getlist(field.name)
        # An empty select is no choice, even for a text field.
        optional = field.nullable or field.loader is not None
        blank = values == [""] and (optional or field.kind not in TEXT_KINDS)
        if values and not blank:
            data[field.name] = values
    return data


def read_form(
    form: type[Schema], fields: tuple[FormField, ...], request: Request
) -> tuple[Any, dict[str, str]]:
    """``(instance, {})`` for a valid submission, else ``(None, errors)``. Only the
    declared fields are read, so ``csrf`` and extra keys never reach the schema."""
    try:
        return form.validate_text(form_input(fields, request)), {}
    except ValidationError as exc:
        names = {field.name for field in fields}
        errors: dict[str, str] = {}
        for detail in exc.details:
            root = detail.path.split(".")[0]
            errors.setdefault(root if root in names else "", detail.message)
        return None, errors


# -- @site.action request, spec, execution -----------------------------------


type ActionHandler = Callable[..., Awaitable[Redirect]]


@dataclasses.dataclass(slots=True)
class ActionRequest[S]:
    """What an ``@site.action`` handler receives."""

    request: Request
    principal: Caller[Any]
    data: S | None = None
    path: str = ""
    _site: Site | None = dataclasses.field(default=None, repr=False, compare=False)
    _audit_action: str | None = dataclasses.field(
        default=None, repr=False, compare=False
    )
    _staged_audit: AuditEntry | None = dataclasses.field(
        default=None, repr=False, compare=False
    )

    def admin_url(self, *parts: str, **query: str) -> str:
        """Build an admin URL under the mounted admin prefix."""
        if self._site is None:
            return "/" + "/".join(quote(p, safe="") for p in parts)
        return self._site.url(*parts, **query)

    def can(self, permission: str | Sequence[str]) -> bool:
        """Check whether the caller holds ``permission`` (all if a sequence)."""
        if self._site is None:
            return False
        return self._site.has_permissions(permission)

    async def row[M: Model](
        self,
        model: type[M],
        key: object,
        action: str = "view",
        *,
        slug: str | None = None,
        narrow: Callable[[QuerySet[M]], QuerySet[M]] | None = None,
    ) -> M:
        """The row of ``model`` with primary key ``key``, if the registered
        ``ModelAdmin`` lets the caller ``view`` it and ``action`` it; otherwise
        ``NotFound`` (a ``404``). See ``PageRequest.row``. ``narrow`` adds to the
        query. It does not lock unless ``narrow`` adds ``for_update()``, in an
        action that holds a transaction."""
        if self._site is None:
            raise NotFound("Not found.")
        return await self._site.scoped_row(model, key, action, slug, narrow)

    def return_to(self, fallback: str) -> str:
        """Return the posted ``return_to`` path if it is safe inside the admin,
        otherwise ``fallback``."""
        raw = self.request.POST.get("return_to") or self.request.GET.get(
            "return_to", ""
        )
        if self._site is None:
            return safe_admin_path("", raw) or fallback
        return safe_admin_path(self._site.admin.base, raw) or fallback

    def audit(
        self,
        *,
        target_type: str,
        target_id: str,
        summary: str,
        metadata: Mapping[str, AuditMetadataValue] | None = None,
    ) -> AuditEntry:
        """Stage a structured audit entry to be persisted inside this action's
        database transaction before commit."""
        if self._audit_action is None:
            raise RuntimeError(
                "action.audit() requires audit='...' on @site.action(...)"
            )
        if self._staged_audit is not None:
            raise RuntimeError("action.audit() may only be called once per action")
        entry = AuditEntry(
            action=self._audit_action,
            actor=self.principal.id,
            target_type=target_type,
            target_id=target_id,
            summary=summary,
            occurred_at=utc_now(),
            metadata=metadata or {},
        )
        self._staged_audit = entry
        return entry


@dataclasses.dataclass(frozen=True, slots=True)
class ActionSpec:
    """One registered ``@site.action`` POST endpoint."""

    key: str
    path: str
    root: str
    segments: tuple[str, ...]
    params: tuple[str, ...]
    param_types: tuple[tuple[str, type[Any]], ...]
    shape: tuple[str, ...]
    permissions: tuple[str, ...] | None
    form: type[Schema] | None
    fields: tuple[FormField, ...]
    notices: Mapping[str, str]
    atomic: bool
    audit: str | None
    handler: ActionHandler
    files: tuple[FileParam, ...] = ()
    confirm: ConfirmText[Any] = ""


def check_action_confirm(
    refuse: str,
    confirm: ConfirmText[Any],
) -> None:
    if not isinstance(confirm, str) and not callable(confirm):
        raise RegistrationError(
            refuse + "confirm must be a string or a function of a ConfirmContext"
        )
    if not confirm:
        return
    if isinstance(confirm, str) and (
        not confirm.strip() or len(confirm) > _MAX_ACTION_CONFIRMATION
    ):
        raise RegistrationError(
            refuse + f"confirm must contain 1 to {_MAX_ACTION_CONFIRMATION} characters"
        )


def build_action_spec(  # noqa: PLR0913 - mirrors @site.action decorator options
    parsed: ParsedPath,
    handler: ActionHandler,
    *,
    permission: str | Sequence[str] | None,
    form: type[Schema] | None,
    notices: Mapping[str, str] | None,
    atomic: bool,
    audit: str | None,
    confirm: ConfirmText[Any] = "",
) -> ActionSpec:
    refuse = f"admin: action {parsed.template} "
    if not is_async(handler):
        raise RegistrationError(refuse + "handler must be an async callable")
    if not isinstance(atomic, bool):
        raise RegistrationError(refuse + "atomic must be True or False")
    if audit is not None:
        if not isinstance(audit, str) or not audit.strip() or "\x00" in audit:
            raise RegistrationError(refuse + "audit must be non-empty text")
        if len(audit) > _MAX_ACTION_NAME:
            raise RegistrationError(
                refuse + f"audit name exceeds {_MAX_ACTION_NAME} characters"
            )
        if not atomic:
            raise RegistrationError(refuse + "audited actions must be atomic=True")
    perms = normalize_permissions(permission, refuse)
    declared = check_notices(refuse, notices)
    if form is not None and not (isinstance(form, type) and issubclass(form, Schema)):
        raise RegistrationError(refuse + "form must be a Schema class")
    fields = fields_for_schema(refuse, form) if form is not None else ()
    param_types = check_handler_params(handler, parsed.params, refuse)
    posted = {*RESERVED_FIELDS, "return_to", *(field.name for field in fields)}
    files = file_params(refuse, handler, {*posted, *parsed.params})
    check_action_confirm(refuse, confirm)
    return ActionSpec(
        key=parsed.key,
        path=parsed.template,
        root=parsed.root,
        segments=parsed.segments,
        params=parsed.params,
        param_types=param_types,
        shape=parsed.shape,
        permissions=perms,
        form=form,
        fields=fields,
        notices=declared,
        atomic=atomic,
        audit=audit,
        handler=handler,
        files=files,
        confirm=confirm,
    )


def _action_redirect(site: Site, spec: ActionSpec, target: Redirect) -> Response:
    if target.to is None:
        raise TypeError(
            f"admin action {spec.path} must return Redirect(to=...) with a target path"
        )
    done = ""
    if target.outcome is not None:
        done = outcome_done(site, target.outcome)
    if target.notice is not None:
        if target.notice not in spec.notices:
            raise ValueError(
                f"admin action {spec.path}: Redirect(notice={target.notice!r}) "
                "is not declared in the action's notices="
            )
        done = done_code("act", spec.key, target.notice, target.tone)
    location = build_redirect_location(
        site.admin.base, target.to, query=target.query, done=done
    )
    return Response(303, headers=[("location", location)])


class _AuditSinkError(Exception):
    """Wraps an audit sink failure so it is never mapped to a domain 409 refusal."""


async def _run_action_once(
    site: Site,
    spec: ActionSpec,
    action_req: ActionRequest[Any],
    bound: Mapping[str, Any],
) -> Response:
    result = await spec.handler(action_req, **bound)
    if not isinstance(result, Redirect):
        raise TypeError(
            f"admin action {spec.path} returned {type(result).__name__}; "
            "return Redirect(to=...)"
        )
    response = _action_redirect(site, spec, result)
    if spec.audit is not None:
        if action_req._staged_audit is None:
            raise RuntimeError(
                f"admin action {spec.path} declares audit={spec.audit!r} "
                "but did not call action.audit(...)"
            )
        assert site.admin.audit is not None  # noqa: S101 - verified at Admin.api()
        try:
            await site.admin.audit(action_req._staged_audit)
        except Exception as exc:
            raise _AuditSinkError(str(exc)) from exc
    return response


async def _execute_action(
    site: Site,
    spec: ActionSpec,
    bound: Mapping[str, Any],
    data: Any,
    raw_params: Mapping[str, str],
) -> Response:
    concrete = render_concrete_path(
        site.admin.base, spec.segments, raw_params, slash=site.admin.trailing_slash
    )
    action_req: ActionRequest[Any] = ActionRequest(
        request=site.request,
        principal=site.principal,
        data=data,
        path=concrete,
        _site=site,
        _audit_action=spec.audit,
    )
    problem: tuple[int, str] | None = None
    try:
        if spec.atomic:
            async with current_database().atomic():
                return await _run_action_once(site, spec, action_req, bound)
        return await _run_action_once(site, spec, action_req, bound)
    except (NotFound, OutOfScope) as exc:
        problem = (404, str(exc) or "Not found.")
    except FormError as exc:
        if shows_form(site, spec):
            return await show_refused(site, spec, raw_params, exc.errors)
        problem = (422, str(exc) or "Invalid input.")
    except Deadlock:
        raise  # MySQL rolled the whole transaction back
    except REFUSALS as exc:
        problem = (409, refusal_message(exc))
    return await site.problem(*problem)


def shows_form(site: Site, spec: ActionSpec) -> bool:
    takes_input = spec.form is not None or bool(spec.files)
    return takes_input and FORM_FIELD in site.request.POST


async def refuse_input(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    errors: Mapping[str, str],
) -> Response:
    """The answer to input that does not validate."""
    if shows_form(site, spec):
        return await show_refused(site, spec, raw_params, errors)
    return await site.problem(422, "; ".join(errors.values()))


async def show_refused(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    errors: Mapping[str, str],
) -> Response:
    # pages imports this module, so its form rendering is read here
    from hinoki.admin.pages import refused_action_form  # noqa: PLC0415

    path = render_concrete_path(
        site.admin.base, spec.segments, raw_params, slash=site.admin.trailing_slash
    )
    return await refused_action_form(site, spec, path, errors)


def _confirm_card(  # noqa: PLR0913 - confirmation card variants
    site: Site,
    action: str,
    back: str | None,
    cancel: str,
    text: str,
    *,
    token: str | None,
    button_label: str,
    button_tone: Tone | str,
    can_confirm: bool,
    stage_id: str | None,
) -> Raw:
    from hinoki.admin.pages import action_button_class  # noqa: PLC0415

    posted = site.request.POST
    if not can_confirm:
        return Raw(
            '<div class="hn-card hn-confirm">'
            f'<p class="hn-confirm-message">{escape(text)}</p>'
            f'<p class="hn-actions"><a class="hn-btn" href="{escape(cancel)}">'
            "Cancel</a></p></div>"
        )
    btn_class = action_button_class(button_tone or posted.get(TONE_FIELD, ""))
    label = button_label or posted.get(LABEL_FIELD, "") or "Confirm"
    if stage_id is not None:
        hidden_parts = [
            f'<input type="hidden" name="csrf" value="{escape(site.token)}">',
            f'<input type="hidden" name="return_to" value="{escape(back)}">'
            if back
            else "",
            f'<input type="hidden" name="{STAGE_FIELD}" value="{escape(stage_id)}">',
            f'<input type="hidden" name="{CONFIRMED_FIELD}" '
            f'value="{escape(token or "")}">',
        ]
        return Raw(
            f'<form method="post" action="{escape(action)}" class="hn-card hn-confirm">'
            f"{''.join(hidden_parts)}"
            f'<p class="hn-confirm-message">{escape(text)}</p>'
            '<p class="hn-actions">'
            f'<button class="{btn_class}" type="submit">{escape(label)}</button>'
            f'<button class="hn-btn" type="submit" name="{CANCEL_FIELD}" value="1">'
            "Cancel</button>"
            "</p></form>"
        )
    parts = [
        f'<input type="hidden" name="return_to" value="{escape(back)}">'
        if back
        else "",
        f'<input type="hidden" name="{CONFIRMED_FIELD}" value="{escape(token)}">'
        if token is not None
        else "",
    ]
    return site.admin.templates.render(
        "confirm",
        action=action,
        csrf=site.token,
        hidden=Raw("".join(parts)),
        message=text,
        button_class=btn_class,
        button_label=label,
        cancel=cancel,
    )


async def ask_first(  # noqa: PLR0913 - confirmation rendering options
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    *,
    message: str | None = None,
    token: str | None = None,
    expired: bool = False,
    title: str = "Confirm",
    blocks: tuple[Block, ...] = (),
    button_label: str = "",
    button_tone: Tone | str = "",
    can_confirm: bool = True,
    stage_id: str | None = None,
) -> Response:
    """The page a confirmed action or ``ActionButton(confirm=...)`` leads to."""
    # pages imports this module, so its preview renderer is read here
    from hinoki.admin.pages import render_confirm_blocks  # noqa: PLC0415

    posted = site.request.POST
    action = render_concrete_path(
        site.admin.base, spec.segments, raw_params, slash=site.admin.trailing_slash
    )
    back = safe_admin_path(site.admin.base, posted.get("return_to", ""))
    cancel = back or site.url()
    text = posted.get(CONFIRM_FIELD, "") if message is None else message
    preview_html = render_confirm_blocks(site, f"admin action {spec.path}", blocks)
    card = _confirm_card(
        site,
        action,
        back,
        cancel,
        text,
        token=token,
        button_label=button_label,
        button_tone=button_tone,
        can_confirm=can_confirm,
        stage_id=stage_id,
    )
    body = Raw(f"{preview_html}{card}")
    notice = site.parts.toned_notice(Tone.WARN, CONFIRM_EXPIRED) if expired else Raw("")
    return await site.page(title, body, notice=notice, active=spec.root)


async def ask_signed(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
    purpose: str,
    *,
    expired: bool = False,
) -> Response:
    """The confirmation page of an action with ``confirm=``: a fresh signed
    token, and the fixed text or the one ``confirm`` builds."""
    title, message = "Confirm", spec.confirm
    blocks: tuple[Block, ...] = ()
    button_label = ""
    button_tone: Tone | str = ""
    can_confirm = True
    if not isinstance(message, str):
        context: ConfirmContext[Any] = ConfirmContext(
            site.principal, spec.path, params=bound, _site=site
        )
        built = await resolve(message, context)
        if not isinstance(built, Confirmation):
            return await site.problem(*(built or (409, FAILED)))
        title, message = built.title, built.body
        blocks = built.blocks
        button_label = built.submit
        button_tone = built.tone
        can_confirm = built.can_confirm
    token = (
        site.admin.csrf.confirm_token(
            site.principal.id, csrf_nonce(site.token), purpose
        )
        if can_confirm
        else None
    )
    return await ask_first(
        site,
        spec,
        raw_params,
        message=message,
        token=token,
        expired=expired,
        title=title,
        blocks=blocks,
        button_label=button_label,
        button_tone=button_tone,
        can_confirm=can_confirm,
    )


async def check_action_confirmation(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
) -> Response | None:
    """Enforce a signed confirmation token when ``spec.confirm`` is declared."""
    action = render_concrete_path(
        site.admin.base, spec.segments, raw_params, slash=site.admin.trailing_slash
    )
    purpose = f"action\x00{spec.key}\x00{action}"
    if CONFIRMED_FIELD not in site.request.POST:
        return await ask_signed(site, spec, raw_params, bound, purpose)
    nonce = csrf_nonce(site.request.POST.get(CSRF_FIELD, ""))
    status = site.admin.csrf.confirm_check(
        site.request.POST[CONFIRMED_FIELD], site.principal.id, nonce, purpose
    )
    if status == "invalid":
        return await site.problem(403, CONFIRM_INVALID)
    if status == "expired":
        return await ask_signed(site, spec, raw_params, bound, purpose, expired=True)
    return None


async def _early_action_response(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
) -> Response | None:
    if spec.confirm:
        return await check_action_confirmation(site, spec, raw_params, bound)
    if CONFIRM_FIELD in site.request.POST:
        return await ask_first(site, spec, raw_params)
    return None


def _needs_staging(spec: ActionSpec) -> bool:
    return bool(spec.confirm) and (spec.form is not None or bool(spec.files))


async def _resolve_staged_preview(
    site: Site,
    spec: ActionSpec,
    bound: Mapping[str, Any],
    data: Any,
    files: Mapping[str, Any],
) -> Confirmation | tuple[int, str] | dict[str, str]:
    if isinstance(spec.confirm, str):
        return Confirmation("Confirm", spec.confirm)
    context: ConfirmContext[Any] = ConfirmContext(
        site.principal,
        spec.path,
        params=bound,
        data=data,
        files=files,
        _site=site,
    )
    try:
        built = await resolve(spec.confirm, context, allow_form_error=True)
    except FormError as exc:
        return exc.errors
    return built if isinstance(built, Confirmation) else (built or (409, FAILED))


async def _stage_and_preview(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
    concrete: str,
) -> Response:
    data, files, errors = await read_input(site, spec)
    early_resp: Response | None = (
        await refuse_input(site, spec, raw_params, errors) if errors else None
    )
    built: Confirmation | tuple[int, str] | dict[str, str] | None = None
    if early_resp is None:
        built = await _resolve_staged_preview(site, spec, bound, data, files)
        if isinstance(built, dict):
            early_resp = await refuse_input(site, spec, raw_params, built)
        elif not isinstance(built, Confirmation):
            early_resp = await site.problem(*built)
    if early_resp is not None:
        return early_resp
    assert isinstance(built, Confirmation)  # noqa: S101
    if not built.can_confirm:
        return await ask_first(
            site,
            spec,
            raw_params,
            message=built.body,
            title=built.title,
            blocks=built.blocks,
            can_confirm=False,
        )
    try:
        staged = site.admin.staging.stage(
            site.principal.id,
            spec.key,
            concrete,
            data,
            files,
            form_text=None
            if spec.form is None
            else form_input(spec.fields, site.request),
        )
    except Refusal as exc:
        return await site.problem(409, str(exc))
    purpose = f"action-staged\x00{spec.key}\x00{concrete}\x00{staged.stage_id}"
    token = site.admin.csrf.confirm_token(
        site.principal.id, csrf_nonce(site.token), purpose
    )
    return await ask_first(
        site,
        spec,
        raw_params,
        message=built.body,
        token=token,
        title=built.title,
        blocks=built.blocks,
        button_label=built.submit,
        button_tone=built.tone,
        stage_id=staged.stage_id,
    )


async def _run_consumed_stage(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
    concrete: str,
    stage_id: str,
) -> Response:
    staged = site.admin.staging.consume(
        stage_id,
        subject=site.principal.id,
        action_key=spec.key,
        concrete_path=concrete,
    )
    if staged is None:
        return await site.problem(409, CONFIRM_USED)
    try:
        try:
            restored = staged.restore_files()
        except Refusal as exc:
            return await site.problem(409, str(exc))
        data = staged.data
        if data is None and staged.form_text is not None:
            data, errors = await rebuild_staged_form(
                spec, staged.form_text, site.principal
            )
            if errors:
                return await site.problem(409, "; ".join(errors.values()))
        return await _execute_action(
            site, spec, {**bound, **restored}, data, raw_params
        )
    finally:
        staged.cleanup()


async def _confirm_or_cancel_staged(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
    concrete: str,
) -> Response:
    stage_id = site.request.POST.get(STAGE_FIELD, "")
    if not stage_id:
        return await site.problem(403, CONFIRM_INVALID)
    purpose = f"action-staged\x00{spec.key}\x00{concrete}\x00{stage_id}"
    nonce = csrf_nonce(site.request.POST.get(CSRF_FIELD, ""))
    status = site.admin.csrf.confirm_check(
        site.request.POST[CONFIRMED_FIELD], site.principal.id, nonce, purpose
    )
    if status == "invalid":
        response = await site.problem(403, CONFIRM_INVALID)
    elif CANCEL_FIELD in site.request.POST:
        site.admin.staging.discard(stage_id, subject=site.principal.id)
        site.admin.staging.sweep()
        back = (
            safe_admin_path(site.admin.base, site.request.POST.get("return_to", ""))
            or site.url()
        )
        response = Response(303, headers=[("location", back)])
    elif status == "expired":
        site.admin.staging.discard(stage_id, subject=site.principal.id)
        site.admin.staging.sweep()
        response = await site.problem(409, CONFIRM_EXPIRED)
    else:
        response = await _run_consumed_stage(
            site, spec, raw_params, bound, concrete, stage_id
        )
    return response


async def _serve_staged_action(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
) -> Response:
    concrete = render_concrete_path(
        site.admin.base, spec.segments, raw_params, slash=site.admin.trailing_slash
    )
    if CONFIRMED_FIELD not in site.request.POST:
        return await _stage_and_preview(site, spec, raw_params, bound, concrete)
    return await _confirm_or_cancel_staged(site, spec, raw_params, bound, concrete)


async def _dispatch_action(
    site: Site,
    spec: ActionSpec,
    raw_params: Mapping[str, str],
    bound: Mapping[str, Any],
) -> Response:
    if _needs_staging(spec):
        return await _serve_staged_action(site, spec, raw_params, bound)
    early = await _early_action_response(site, spec, raw_params, bound)
    if early is not None:
        return early
    data, files, errors = await read_input(site, spec)
    if errors:
        return await refuse_input(site, spec, raw_params, errors)
    return await _execute_action(site, spec, {**bound, **files}, data, raw_params)


async def serve_action(
    site: Site, spec: ActionSpec, raw_params: Mapping[str, str]
) -> Response:
    """Execute one ``@site.action`` POST request after the admin's access policy."""
    problem: str | None = None
    status = 404
    bound: dict[str, Any] | None = None
    if not site.may_open_action(spec):
        problem = "No such model."
    elif not site.csrf_ok():
        status, problem = 403, EXPIRED
    else:
        bound = bind_path_params(spec.param_types, raw_params)
        if bound is None:
            problem = "Not found."
    if problem is not None:
        return await site.problem(status, problem)
    assert bound is not None  # noqa: S101
    return await _dispatch_action(site, spec, raw_params, bound)


async def read_input(
    site: Site, spec: ActionSpec
) -> tuple[Any, Mapping[str, Any], Mapping[str, str]]:
    """The validated form, the files by parameter name, and every problem."""
    data: Any = None
    errors: dict[str, str] = {}
    if spec.form is not None:
        data, errors = await read_checked_form(spec.form, spec.fields, site)
    files, problems = read_uploads(spec.files, site.request)
    return data, files, {**errors, **problems}


def attach_path_signature(
    fn: Callable[..., Awaitable[Response]], param_names: tuple[str, ...]
) -> Callable[..., Awaitable[Response]]:
    """Attach explicit path parameter annotations so Hinoki's binder binds them."""
    params = [
        inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("request", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("principal", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        *(
            inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=str)
            for name in param_names
        ),
    ]
    fn.__signature__ = inspect.Signature(params, return_annotation=Response)  # type: ignore[attr-defined]
    annotations = dict(getattr(fn, "__annotations__", {}))
    for name in param_names:
        annotations[name] = str
    fn.__annotations__ = annotations
    return fn


def action_view(
    key: str, param_names: tuple[str, ...]
) -> Callable[..., Awaitable[Response]]:
    """The route handler of one ``@site.action``."""

    async def view(
        self: Any,
        request: Request,
        principal: Caller[Any],
        **raw_params: str,
    ) -> Response:
        admin = self.admin
        return await serve_action(
            Site(admin, request, principal), admin.actions[key], raw_params
        )

    return attach_path_signature(view, param_names)
