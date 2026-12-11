"""Files taken by an ``@site.action``.

A file is a parameter of the handler,
``file: Annotated[UploadedFile, admin.File(...)]``; ``UploadedFile | None`` makes
it optional. The parameter's name is the form field's name.
"""

from __future__ import annotations

import dataclasses
import inspect
import re
import types
import typing
from collections.abc import Callable, Collection
from typing import Annotated, Any

from hinoki.admin.forms import FormField, label_of
from hinoki.errors import RegistrationError
from hinoki.handlerhints import hints_of, module_scope_hints, signature_of
from hinoki.http.request import Request
from hinoki.parsers import UploadedFile
from hinoki.settings import MAX_BODY_LIMIT

DEFAULT_FILE_BYTES = 1024 * 1024
EXTENSION = re.compile(r"(\.[A-Za-z0-9_-]+)+")
NAMED = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


@dataclasses.dataclass(frozen=True, slots=True)
class File:
    """The limits of one uploaded file.

    ``max_bytes`` is checked after the request is read, so it cannot raise
    ``execution.max_body_bytes``, which bounds the whole request. ``accept``
    lists the file name extensions allowed, such as ``(".csv",)``; empty allows
    any. Neither says anything about the content: validate it before use."""

    max_bytes: int = DEFAULT_FILE_BYTES
    accept: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 1 <= self.max_bytes <= MAX_BODY_LIMIT:
            raise ValueError(f"File max_bytes must be 1 to {MAX_BODY_LIMIT}")
        if not isinstance(self.accept, tuple) or not all(
            isinstance(item, str) and EXTENSION.fullmatch(item) for item in self.accept
        ):
            raise ValueError(
                f'File accept must be a tuple of extensions like (".csv",), '
                f"got {self.accept!r}"
            )


@dataclasses.dataclass(frozen=True, slots=True)
class FileParam:
    """One file parameter of an action handler."""

    name: str
    rule: File
    required: bool


def flatten(annotation: Any) -> tuple[list[Any], list[File]]:
    """The types of an annotation and its ``File`` markers, looking through
    ``Annotated`` and unions."""
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        found, markers = flatten(annotation.__origin__)
        own = [item for item in annotation.__metadata__ if isinstance(item, File)]
        return found, markers + own
    if origin not in (typing.Union, types.UnionType):
        return [annotation], []
    found, markers = [], []
    for arg in typing.get_args(annotation):
        inner, more = flatten(arg)
        found += inner
        markers += more
    return found, markers


def file_param(refuse: str, name: str, annotation: Any) -> FileParam | None:
    found, markers = flatten(annotation)
    if not markers and UploadedFile not in found:
        return None
    others = [item for item in found if item not in (UploadedFile, type(None))]
    if len(markers) != 1 or others or UploadedFile not in found:
        raise RegistrationError(
            f"{refuse}parameter {name!r} must be annotated as "
            "Annotated[UploadedFile, admin.File(...)], optionally '| None'"
        )
    return FileParam(name, markers[0], type(None) not in found)


def parameter_hint(
    refuse: str, target: Callable[..., Any], name: str, written: Any
) -> Any:
    """One parameter's type, resolved without the others."""
    try:
        found = module_scope_hints(target, {name: written}, include_extras=True)
    except (NameError, TypeError):
        if "File" in str(written):
            raise RegistrationError(
                f"{refuse}the annotation of parameter {name!r} cannot be resolved; "
                "import what it names outside TYPE_CHECKING"
            ) from None
        return None
    return found[name]


def parameter_hints(refuse: str, target: Callable[..., Any]) -> dict[str, Any]:
    """The types of the parameters. An annotation that cannot be resolved, such
    as a return type imported only for type checkers, must not hide a file."""
    try:
        return hints_of(target, include_extras=True)
    except (NameError, TypeError):
        return {
            name: parameter_hint(refuse, target, name, parameter.annotation)
            for name, parameter in signature_of(target).parameters.items()
            if parameter.annotation is not inspect.Parameter.empty
        }


def file_params(
    refuse: str, handler: Callable[..., Any], taken: Collection[str]
) -> tuple[FileParam, ...]:
    """The file parameters of ``handler``. ``taken`` are the names the form
    already posts."""
    target: Callable[..., Any] = (
        handler
        if inspect.isfunction(handler) or inspect.ismethod(handler)
        else getattr(handler, "__call__", handler)  # noqa: B004 - a callable instance
    )
    hints = parameter_hints(refuse, target)
    found = []
    for position, (name, parameter) in enumerate(
        signature_of(target).parameters.items()
    ):
        spec = file_param(refuse, name, hints.get(name))
        if spec is None:
            continue
        if position == 0:
            raise RegistrationError(
                f"{refuse}the first parameter receives the ActionRequest, "
                f"so {name!r} cannot be a file"
            )
        if parameter.kind not in NAMED or name in taken:
            raise RegistrationError(
                f"{refuse}file parameter {name!r} needs a name the form does not "
                "already use"
            )
        found.append(spec)
    return tuple(found)


def upload_fields(files: tuple[FileParam, ...]) -> tuple[FormField, ...]:
    return tuple(
        FormField(
            item.name,
            label_of(item.name),
            "file",
            item.required,
            not item.required,
            False,
            None,
            UploadedFile,
            accept=",".join(item.rule.accept),
        )
        for item in files
    )


def size_text(size: int) -> str:
    for unit, step in (("MiB", 1024 * 1024), ("KiB", 1024)):
        if size >= step:
            return f"{size / step:.3g} {unit}"
    return f"{size} bytes"


def file_problem(rule: File, sent: list[UploadedFile]) -> str:
    """Why the files posted for one field are refused, or ``""``."""
    if len(sent) > 1:
        return "Choose one file."
    allowed = tuple(item.lower() for item in rule.accept)
    if allowed and not sent[0].filename.lower().endswith(allowed):
        return f"Choose a file ending in {' or '.join(rule.accept)}."
    if sent[0].size > rule.max_bytes:
        return f"The file is larger than {size_text(rule.max_bytes)}."
    return ""


def read_uploads(
    files: tuple[FileParam, ...], request: Request
) -> tuple[dict[str, UploadedFile | None], dict[str, str]]:
    """``(values, errors)`` for the declared file fields of a submission."""
    values: dict[str, UploadedFile | None] = {}
    errors: dict[str, str] = {}
    for item in files:
        # A browser posts an untouched file input as a nameless, empty file.
        sent = [
            upload
            for upload in request.FILES.getlist(item.name)
            if upload.filename or upload.content
        ]
        if not sent:
            values[item.name] = None
            if item.required:
                errors[item.name] = "Choose a file."
        elif problem := file_problem(item.rule, sent):
            errors[item.name] = problem
        else:
            values[item.name] = sent[0]
    return values, errors
