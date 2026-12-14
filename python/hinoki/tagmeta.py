"""Descriptions of the OpenAPI tags: the objects of the document's top-level ``tags``.

``Hinoki(tags=[TagMetadata("tasks", description="Task management")])`` declares
them. The tag names an action uses stay on the action (``tags=[...]``); a name with
no metadata is still a valid tag and is not added to the top-level list.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from hinoki.errors import RegistrationError

__all__ = ["ExternalDocs", "TagMetadata", "check_tag_metadata", "tag_objects"]


@dataclass(frozen=True, slots=True)
class ExternalDocs:
    """A link to more documentation (an OpenAPI External Documentation Object)."""

    url: str
    description: str | None = None


@dataclass(frozen=True, slots=True)
class TagMetadata:
    """One OpenAPI Tag Object.

    ``summary``, ``parent`` (another declared tag) and ``kind`` exist only in
    OpenAPI 3.2; a 3.1 document keeps ``name``, ``description`` and
    ``externalDocs``.
    """

    name: str
    description: str | None = None
    summary: str | None = None
    parent: str | None = None
    kind: str | None = None
    external_docs: ExternalDocs | None = None


def check_tag_metadata(tags: Sequence[TagMetadata]) -> tuple[TagMetadata, ...]:
    """The declarations in order, or a ``RegistrationError`` for the first bad one."""
    if isinstance(tags, str | TagMetadata):
        raise RegistrationError("tags=... takes a list of TagMetadata")
    found: dict[str, TagMetadata] = {}
    for tag in tags:
        if not isinstance(tag, TagMetadata):
            raise RegistrationError(f"tags=... takes TagMetadata, got {tag!r}")
        _check_text("name", tag.name, tag.name)
        if tag.name in found:
            raise RegistrationError(f"tag {tag.name!r} is described twice")
        _check_fields(tag)
        found[tag.name] = tag
    for tag in found.values():
        _check_parent(tag, found)
    return tuple(found.values())


def _check_text(field: str, value: object, tag: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise RegistrationError(
            f"tag {tag!r}: {field} takes a non-empty string, got {value!r}"
        )


def _check_fields(tag: TagMetadata) -> None:
    for field in ("description", "summary", "kind", "parent"):
        value = getattr(tag, field)
        if value is not None:
            _check_text(field, value, tag.name)
    docs = tag.external_docs
    if docs is None:
        return
    if not isinstance(docs, ExternalDocs):
        raise RegistrationError(
            f"tag {tag.name!r}: external_docs takes ExternalDocs, got {docs!r}"
        )
    parts = urlsplit(docs.url) if isinstance(docs.url, str) else None
    if parts is None or not parts.scheme or not parts.netloc:
        raise RegistrationError(
            f"tag {tag.name!r}: external_docs url must be an absolute URL, "
            f"got {docs.url!r}"
        )
    if docs.description is not None:
        _check_text("external_docs description", docs.description, tag.name)


def _check_parent(tag: TagMetadata, found: dict[str, TagMetadata]) -> None:
    """The parent exists and the chain above ``tag`` does not return to it."""
    seen = {tag.name}
    current = tag
    while current.parent is not None:
        parent = found.get(current.parent)
        if parent is None:
            raise RegistrationError(
                f"tag {current.name!r}: parent {current.parent!r} is not a "
                "described tag"
            )
        if parent.name in seen:
            raise RegistrationError(
                f"tag {tag.name!r}: its parents lead back to {parent.name!r}"
            )
        seen.add(parent.name)
        current = parent


def tag_objects(
    tags: Sequence[TagMetadata], *, spec_version: str
) -> list[dict[str, Any]]:
    """The Tag Objects of a document, in declaration order."""
    objects: list[dict[str, Any]] = []
    for tag in tags:
        entry: dict[str, Any] = {"name": tag.name}
        if spec_version == "3.2":
            _put(entry, "summary", tag.summary)
        _put(entry, "description", tag.description)
        if spec_version == "3.2":
            _put(entry, "parent", tag.parent)
            _put(entry, "kind", tag.kind)
        if tag.external_docs is not None:
            docs: dict[str, str] = {"url": tag.external_docs.url}
            _put(docs, "description", tag.external_docs.description)
            entry["externalDocs"] = docs
        objects.append(entry)
    return objects


def _put(target: dict[str, Any], key: str, value: str | None) -> None:
    if value is not None:
        target[key] = value
