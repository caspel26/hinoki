"""Columns declared ``field(encrypted=True)``: the model holds the text, the
database holds what the key ring of the database sealed.

A ``field(hash_of=...)`` column holds a keyed hash of an encrypted one, so that
an exact value can be looked up.

Values are sealed where a statement's parameters are built and opened where a row
becomes a model, so nothing else in the ORM sees the sealed text. The context of
a column is ``<table>.<column>`` unless the field names one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from hinoki.errors import FieldError
from hinoki.fieldtypes import normalize_text
from hinoki.keyring import MAX_PLAINTEXT, KeyRing, KeyRingError
from hinoki.orm.context import current_database

if TYPE_CHECKING:
    from hinoki.orm.model import Model


def database_ring(column: str) -> KeyRing:
    """The ring of the current database; without one nothing is sealed or opened."""
    ring = current_database().keyring
    if ring is None:
        raise RuntimeError(
            f"{column} is encrypted and the database has no keyring: pass "
            "Database.connect(keyring=...) or set database.encryption_keys"
        )
    return ring


def context_of(model: type[Model], name: str) -> str:
    """Read at each use: ``@db.table`` names the table after the class exists."""
    return model.__encrypted_columns__[name] or f"{model.__table__}.{name}"


def hash_ring(column: str) -> KeyRing:
    """The hash keys of the current database; without them nothing is hashed."""
    ring = current_database().hash_keyring
    if ring is None:
        raise RuntimeError(
            f"{column} is a keyed hash and the database has no hash keys: pass "
            "Database.connect(hash_keyring=...) or set database.hash_keys"
        )
    return ring


def stored_hashes(model: type[Model], name: str, value: str) -> list[str]:
    """The hashes of ``value`` in the hash column ``name``, one per key."""
    column = f"{model.__name__}.{name}"
    context = model.__hashed_columns__[name][1] or f"{model.__table__}.{name}"
    return hash_ring(column).keyed_hashes(value, context)


def lookup_hashes(model: type[Model], name: str, value: str) -> list[str]:
    """``stored_hashes`` of ``value`` as a write would have stored its source."""
    if name not in model.__hashed_columns__:
        raise FieldError(f"{model.__name__}.{name} is not a hash_of column")
    source = model.__hashed_columns__[name][0]
    if not isinstance(value, str) or plaintext_problem(value):
        raise FieldError(f"{model.__name__}.{name} hashes text only")
    value = normalize_text(value, model.__field_types__[source].info)
    return stored_hashes(model, name, value)


def derive_hashes(
    model: type[Model], assignments: list[tuple[str, Any]]
) -> list[tuple[str, Any]]:
    """``assignments`` (before sealing) with every hash column following its
    source. A hash is never written without the text it is the hash of."""
    values = dict(assignments)
    for name, (source, _) in model.__hashed_columns__.items():
        if source not in values:
            if name in values:
                raise FieldError(
                    f"{model.__name__}.{name} follows {source!r}: write that instead"
                )
            continue
        text = values[source]
        if text is not None and not isinstance(text, str):
            raise FieldError(f"{model.__name__}.{source} takes text only")
        values[name] = None if text is None else stored_hashes(model, name, text)[0]
    return list(values.items())


def reader(model: type[Model], name: str) -> Callable[[Any], str]:
    """Opens the stored text of a column."""
    column = f"{model.__name__}.{name}"

    def open_stored(stored: Any) -> str:
        try:
            return database_ring(column).open_text(stored, context_of(model, name))
        except KeyRingError as error:
            raise KeyRingError(f"{column}: {error}") from None

    return open_stored


def seal_assignments(
    model: type[Model], assignments: list[tuple[str, Any]]
) -> list[tuple[str, Any]]:
    """``assignments`` with the values of encrypted columns sealed."""
    encrypted = model.__encrypted_columns__
    return [
        (name, _seal(f"{model.__name__}.{name}", context_of(model, name), value))
        if name in encrypted and value is not None
        else (name, value)
        for name, value in assignments
    ]


def _seal(column: str, context: str, value: Any) -> str:
    if not isinstance(value, str):
        raise FieldError(f"{column} is encrypted and takes text only")
    return database_ring(column).seal(value, context)


def plaintext_problem(value: object) -> str | None:
    """Why ``value`` cannot be sealed, checked with the other field rules."""
    if not isinstance(value, str):
        return None
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        return "Not valid Unicode text."
    if size > MAX_PLAINTEXT:
        return f"An encrypted value holds at most {MAX_PLAINTEXT} bytes."
    return None


def is_encrypted(model: type[Model], column: str) -> bool:
    """Whether ``column`` (own, or ``rel_<path>.<column>`` through a join) is one."""
    owner, _, name = column.rpartition(".")
    for part in owner.removeprefix("rel_").split("__") if owner else ():
        relation = model.__relations__.get(part)
        if relation is None:
            return False  # pragma: no cover - callers pass valid relation names
        model = relation.model
    return name in model.__encrypted_columns__


def refuse_encrypted(model: type[Model], column: str, use: str) -> None:
    """The database cannot compare or order sealed text: say so."""
    if is_encrypted(model, column):
        raise FieldError(f"{column} is an encrypted column: it cannot be {use}")
