"""Forms derived from model annotations.

Supported column types become inputs (text, textarea, number, checkbox, UUID,
datetime, date, time, decimal, or a select for an enum or a foreign key);
anything else is shown read-only rather than guessed. Conversion from form
text is strict and reports one message per field. On edit, only fields the
user actually changed are converted and saved, so untouched values are never
rewritten by a browser's re-encoding (for example a datetime that a
``datetime-local`` input cannot show).
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import typing
import uuid
from collections.abc import Mapping, Sequence
from datetime import tzinfo
from typing import Any

from hinoki import jsontext
from hinoki.admin.templates import Raw, Templates, escape
from hinoki.jsonvalue import JsonValue
from hinoki.orm import Model
from hinoki.orm.model import MARK, FieldMeta
from hinoki.runtime.binding import to_float, to_int

TEXTAREA_ABOVE = 200
MAX_PASSWORD_FIELD = 1100  # the longest password the admin reads from a form
MAX_TEXT = 100_000
MAX_LINK_KEY = 200  # the longest key text a many-to-many field accepts
LINK_REFUSAL = "Some choices are not available."
MIN_LINK_ROWS, MAX_LINK_ROWS = 3, 10
INT_MIN, INT_MAX = -(2**63), 2**63 - 1
SIMPLE_KINDS: dict[Any, str] = {
    bool: "checkbox",
    int: "number",
    float: "number",
    uuid.UUID: "uuid",
    datetime.datetime: "datetime",
    datetime.date: "date",
    datetime.time: "time",
    decimal.Decimal: "decimal",
}
TEXT_KINDS = {"text", "textarea"}
UTC_ZONE = datetime.UTC
FOLD_COUNT = 2
INPUT_TYPES = {
    "text": "text",
    "number": "text",
    "uuid": "text",
    "datetime": "datetime-local",
    "date": "date",
    "time": "time",
    "decimal": "text",
}
MAX_DECIMAL = 100  # the longest decimal text the admin accepts


class FieldProblem(ValueError):
    """The submitted text cannot be this field's value."""


class Typed(str):
    """Text the user posted for a JSON field, shown again as it was written."""

    __slots__ = ()


@dataclasses.dataclass(frozen=True, slots=True)
class FormField:
    name: str
    label: str
    # text, textarea, number, checkbox, uuid, datetime, json, links or readonly
    kind: str
    required: bool
    nullable: bool
    has_default: bool
    max_length: int | None
    python_type: Any
    references: type[Model] | None = None
    shown_only: bool = False  # rendered disabled, never accepted
    select: bool = False  # a foreign key rendered as a select
    virtual: bool = False  # not a column: an ``Extra`` of the model admin
    choices: tuple[tuple[str, str], ...] = ()  # the options of a ``choices`` extra
    note: str = ""  # help shown under the field
    loader: Any = None  # fills ``choices`` for each request (``admin.Choices``)
    id_prefix: str = ""  # keeps element ids apart when a page has several forms
    accept: str = ""  # the extensions a ``file`` input offers


def label_of(name: str) -> str:
    """``author_id`` reads as "Author"."""
    base = name.removesuffix("_id") if name != "id" else name
    return base.replace("_", " ").capitalize()


def unwrap(annotation: Any) -> tuple[Any, bool]:
    """``(type, nullable)`` for ``T | None``."""
    args = typing.get_args(annotation)
    if args and type(None) in args:
        rest = [a for a in args if a is not type(None)]
        return (rest[0] if len(rest) == 1 else annotation), True
    return annotation, False


def kind_of(python_type: Any, max_length: int | None) -> str:
    if python_type is str:
        long = max_length is None or max_length > TEXTAREA_ABOVE
        return "textarea" if long else "text"
    if isinstance(python_type, type) and issubclass(python_type, enum.Enum):
        return "enum"
    return SIMPLE_KINDS.get(python_type, "readonly")


def json_shape(python_type: Any) -> type | None:
    """``dict`` or ``list`` for a column that holds one, ``object`` for any JSON
    value, ``None`` for a column that is not JSON."""
    if python_type is JsonValue:
        return object
    origin = typing.get_origin(python_type) or python_type
    return origin if origin in (dict, list) else None


def fields_for(
    model: type[Model],
    skip: frozenset[str] = frozenset(),
    readonly: frozenset[str] = frozenset(),
    *,
    creating: bool,
    blank: frozenset[str] = frozenset(),
    json_fields: frozenset[str] = frozenset(),
) -> list[FormField]:
    """Form fields of ``model``. The primary key is a field only on creation and
    only when it has no default to supply it; ``skip`` fields do not appear and
    ``readonly`` ones are shown but never accepted. ``blank`` fields accept empty
    text and ``json_fields`` are edited as JSON."""
    hints = typing.get_type_hints(model)
    found = []
    for item in dataclasses.fields(model):  # type: ignore[arg-type]
        meta: FieldMeta = item.metadata.get(MARK, FieldMeta())
        has_default = (
            item.default is not dataclasses.MISSING
            or item.default_factory is not dataclasses.MISSING
        )
        if item.name in skip or (
            meta.primary_key and not (creating and not has_default)
        ):
            continue
        python_type, nullable = unwrap(hints[item.name])
        kind = (
            "json"
            if item.name in json_fields
            else kind_of(python_type, meta.max_length)
        )
        found.append(
            FormField(
                item.name,
                label_of(item.name),
                kind,
                not (has_default or nullable or item.name in blank),
                nullable,
                has_default,
                meta.max_length,
                python_type,
                meta.references,
                shown_only=item.name in readonly or kind == "readonly",
            )
        )
    return found


def to_datetime(raw: str, zone: tzinfo = UTC_ZONE) -> datetime.datetime:
    """Interpret a form wall time in ``zone`` and return its UTC instant."""
    try:
        value = datetime.datetime.fromisoformat(raw)
    except ValueError:
        raise FieldProblem("use a date and time such as 2026-11-13T09:30") from None
    try:
        return _to_utc(value, zone)
    except OverflowError:
        raise FieldProblem("this date is outside the supported range") from None


def _to_utc(value: datetime.datetime, zone: tzinfo) -> datetime.datetime:
    if value.tzinfo is not None:
        return value.astimezone(datetime.UTC)
    candidates = [value.replace(tzinfo=zone, fold=fold) for fold in (0, 1)]
    valid = [
        candidate
        for candidate in candidates
        if candidate.astimezone(datetime.UTC).astimezone(zone).replace(tzinfo=None)
        == value
    ]
    if not valid:
        raise FieldProblem("this local time does not exist because of a clock change")
    if len(valid) == FOLD_COUNT and valid[0].utcoffset() != valid[1].utcoffset():
        raise FieldProblem("this local time is ambiguous because of a clock change")
    return valid[0].astimezone(datetime.UTC)


def to_uuid(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise FieldProblem("not a valid UUID") from None


def to_number(field: FormField, raw: str) -> int | float:
    convert = to_int if field.python_type is int else to_float
    try:
        value = convert(raw)
    except ValueError:
        word = "whole number" if field.python_type is int else "number"
        raise FieldProblem(f"enter a {word}") from None
    if isinstance(value, int) and not INT_MIN <= value <= INT_MAX:
        raise FieldProblem("the number is out of range")
    return value


def to_date(raw: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        raise FieldProblem("use a date such as 2026-11-13") from None


def to_time(raw: str) -> datetime.time:
    try:
        value = datetime.time.fromisoformat(raw)
    except ValueError:
        raise FieldProblem("use a time such as 09:30") from None
    if value.tzinfo is not None:
        raise FieldProblem("enter a time without a UTC offset")
    return value


def to_decimal(raw: str) -> decimal.Decimal:
    try:
        value = decimal.Decimal(raw)
    except (decimal.InvalidOperation, ValueError):
        value = decimal.Decimal("NaN")
    if len(raw) > MAX_DECIMAL or not value.is_finite():
        raise FieldProblem("enter a decimal number such as 12.50")
    return value


def to_enum(field: FormField, raw: str) -> enum.Enum:
    try:
        return field.python_type[raw]  # type: ignore[no-any-return]
    except KeyError:
        raise FieldProblem("choose one of the options shown") from None


def to_json(field: FormField, raw: str) -> Any:
    if len(raw) > MAX_TEXT:
        raise FieldProblem(f"at most {MAX_TEXT} characters")
    try:
        value = jsontext.loads(raw)
    except ValueError:
        raise FieldProblem("enter valid JSON") from None
    shape = json_shape(field.python_type)
    if shape is not None and not isinstance(value, shape):
        word = "object" if shape is dict else "array"
        raise FieldProblem(f"enter a JSON {word}")
    return value


def to_text(field: FormField, raw: str) -> str:
    if "\x00" in raw:
        raise FieldProblem("remove the NUL character")
    limit = field.max_length or MAX_TEXT
    if len(raw) > limit:
        raise FieldProblem(f"at most {limit} characters")
    return raw


def convert_text(field: FormField, raw: str, zone: tzinfo) -> Any:
    if field.kind == "number":
        return to_number(field, raw)
    if field.kind == "uuid":
        return to_uuid(raw)
    if field.kind == "datetime":
        return to_datetime(raw, zone)
    return convert_other(field, raw)


def convert_other(field: FormField, raw: str) -> Any:
    if field.kind == "enum":
        return to_enum(field, raw)
    if field.kind == "json":
        return to_json(field, raw)
    convert_plain = {"date": to_date, "time": to_time, "decimal": to_decimal}
    if field.kind in convert_plain:
        return convert_plain[field.kind](raw)
    return to_text(field, raw)


def empty(field: FormField, is_text: bool) -> tuple[bool, Any]:
    """What an empty submission means for this field."""
    if is_text and not field.required:
        return True, None if field.nullable else ""
    if field.nullable:
        return True, None
    if field.has_default:
        return False, None
    raise FieldProblem("this field is required")


def convert(
    field: FormField, raw: str | None, zone: tzinfo = UTC_ZONE
) -> tuple[bool, Any]:
    """``(present, value)``: ``present`` is False when the field is left out so
    the model default applies. Raises ``FieldProblem``."""
    if field.kind == "checkbox":
        return True, raw is not None
    is_text = field.kind in TEXT_KINDS
    text = (raw or "").replace("\r\n", "\n") if is_text else (raw or "").strip()
    if text == "":
        return empty(field, is_text)
    return True, convert_text(field, text, zone)


def input_text(value: Any, zone: tzinfo = UTC_ZONE) -> str:
    """The zone-local text a browser input holds without an offset."""
    if isinstance(value, datetime.datetime):
        moment = value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value
        value = moment.astimezone(zone).replace(tzinfo=None)
    if isinstance(value, datetime.datetime | datetime.time):
        return value.isoformat(timespec="seconds")
    if isinstance(value, enum.Enum):
        return value.name
    return "" if value is None else str(value)


def unchanged(
    field: FormField, raw: str | None, original: Any, zone: tzinfo = UTC_ZONE
) -> bool:
    """The submitted text is exactly what the form showed for the stored value."""
    if field.kind == "checkbox":
        return (raw is not None) == bool(original)
    shown = (
        shown_text(field, original, zone)
        if field.kind == "json"
        else input_text(original, zone)
    )
    sent = (
        (raw or "").replace("\r\n", "\n")
        if field.kind in TEXT_KINDS
        else (raw or "").strip()
    )
    return sent == shown.replace("\r\n", "\n") or same_value(field, sent, original)


def same_value(field: FormField, sent: str, original: Any) -> bool:
    """A time or decimal typed differently (``09:30`` for ``09:30:00``, ``12.5``
    for ``12.50``), or JSON laid out differently, that still means the stored
    value."""
    if field.kind not in {"time", "decimal", "json"} or original is None:
        return False
    try:
        value = convert_other(field, sent)
    except FieldProblem:
        return False
    if field.kind == "json":
        # ``==`` would call ``1`` and ``true`` the same value.
        return jsontext.dumps(value, sort_keys=True) == jsontext.dumps(
            original, sort_keys=True
        )
    return bool(value == original)


def collect(
    fields: Sequence[FormField],
    form: Mapping[str, str],
    original: Mapping[str, Any] | None = None,
    zone: tzinfo = UTC_ZONE,
) -> tuple[dict[str, Any], dict[str, str]]:
    """``(values, errors)`` from submitted text. Read-only fields are ignored and,
    when ``original`` (the stored values) is given, so are unchanged fields."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for field in fields:
        if field.shown_only:
            continue
        if field.virtual:
            collect_extra(field, form, original, values, errors)
            continue
        raw = form.get(field.name)
        if original is not None and unchanged(
            field, raw, original.get(field.name), zone
        ):
            continue
        try:
            present, value = convert(field, raw, zone)
        except FieldProblem as exc:
            errors[field.name] = str(exc)
        else:
            if present:
                values[field.name] = value
    return values, errors


def collect_extra(
    field: FormField,
    form: Mapping[str, str],
    original: Mapping[str, Any] | None,
    values: dict[str, Any],
    errors: dict[str, str],
) -> None:
    """One ``Extra``: a password is left out when empty; a set of choices must
    stay inside the offered ones, and is left out on edit when unchanged."""
    if field.kind == "password":
        raw = form.get(field.name, "")
        if len(raw) > MAX_PASSWORD_FIELD:
            errors[field.name] = "that is too long"
        elif raw:
            values[field.name] = raw
        return
    getlist = getattr(form, "getlist", None)
    if field.kind == "links":
        collect_links(
            field, getlist(field.name) if getlist else [], original, values, errors
        )
        return
    sent = frozenset(getlist(field.name) if getlist else ())
    if not sent <= {value for value, _ in field.choices}:
        errors[field.name] = "choose only from the options shown"
    elif original is None or sent != frozenset(original.get(field.name, ())):
        values[field.name] = sent


def collect_links(
    field: FormField,
    raw: Sequence[str],
    original: Mapping[str, Any] | None,
    values: dict[str, Any],
    errors: dict[str, str],
) -> None:
    """The chosen keys of a many-to-many field: bounded by the relation's
    ``max_items`` (kept in ``max_length``) and left out when unchanged."""
    if len(raw) > (field.max_length or 0) or any(len(k) > MAX_LINK_KEY for k in raw):
        errors[field.name] = LINK_REFUSAL
        return
    sent = frozenset(raw)
    if original is None:
        if sent:
            values[field.name] = sent
    elif sent != frozenset(original.get(field.name, ())):
        values[field.name] = sent


def described_by(field: FormField, error: str | None) -> str:
    name = escape(field.id_prefix + field.name)
    ids = []
    if error:
        ids.append(f"e-{name}")
    if field.shown_only or field.note:
        ids.append(f"h-{name}")
    return f'aria-describedby="{" ".join(ids)}"' if ids else ""


def attributes(field: FormField, error: str | None) -> str:
    ident = escape(field.id_prefix + field.name)
    parts = [f'id="f-{ident}"', f'name="{escape(field.name)}"']
    if field.required and field.kind != "checkbox" and not field.shown_only:
        parts.append("required")
    if field.max_length is not None:
        parts.append(f'maxlength="{field.max_length}"')
    if field.shown_only:
        parts.append("disabled")
    if error:
        parts.append('aria-invalid="true"')
    if desc := described_by(field, error):
        parts.append(desc)
    return " ".join(parts)


def select_control(
    field: FormField,
    value: Any,
    attrs: str,
    options: Sequence[tuple[str, str]],
    zone: tzinfo,
) -> Raw:
    chosen = input_text(value, zone)
    rows = []
    if field.nullable or not chosen:
        rows.append('<option value="">—</option>')
    for key, label in options:
        mark = " selected" if key == chosen else ""
        rows.append(f'<option value="{escape(key)}"{mark}>{escape(label)}</option>')
    if chosen and all(key != chosen for key, _ in options):
        rows.append(
            f'<option value="{escape(chosen)}" selected>{escape(chosen)}</option>'
        )
    return Raw(f"<select {attrs}>{''.join(rows)}</select>")


def password_control(_field: FormField, attrs: str) -> Raw:
    """A masked input; a password is never put back into the page."""
    return Raw(f'<input type="password" autocomplete="new-password" {attrs}>')


def file_control(field: FormField, attrs: str) -> Raw:
    """A file input; a chosen file is never put back into the page."""
    accept = f' accept="{escape(field.accept)}"' if field.accept else ""
    return Raw(f'<input type="file"{accept} {attrs}>')


# Inputs whose value is never put back into the page.
UNFILLED = {"password": password_control, "file": file_control}


def choices_control(field: FormField, value: Any, error: str | None = None) -> Raw:
    """A group of checkboxes sharing one name; ``value`` is the checked set."""
    chosen = set(value) if isinstance(value, set | frozenset | list | tuple) else set()
    name = escape(field.name)
    boxes = "".join(
        f'<label class="hn-check"><input type="checkbox" name="{name}" '
        f'value="{escape(key)}"{" checked" if key in chosen else ""}> '
        f"{escape(label)}</label>"
        for key, label in field.choices
    )
    invalid = ' aria-invalid="true"' if error else ""
    desc = described_by(field, error)
    extra = f" {desc}" if desc else ""
    return Raw(
        f'<div class="hn-choices" id="f-{name}" '
        f'role="group"{invalid}{extra}>{boxes}</div>'
    )


def links_control(
    field: FormField, value: Any, error: str | None, options: Sequence[tuple[str, str]]
) -> Raw:
    """A bounded multi-select; ``value`` is the set of chosen keys."""
    chosen = {str(v) for v in value} if isinstance(value, set | frozenset) else set()
    attrs = attributes(dataclasses.replace(field, max_length=None), error)
    rows = "".join(
        f'<option value="{escape(key)}"{" selected" if key in chosen else ""}>'
        f"{escape(label)}</option>"
        for key, label in options
    )
    size = min(max(len(options), MIN_LINK_ROWS), MAX_LINK_ROWS)
    return Raw(f'<select multiple size="{size}" {attrs}>{rows}</select>')


def shown_text(field: FormField, value: Any, zone: tzinfo) -> str:
    """What a plain input shows. A ``JsonValue`` or JSON field is shown as JSON,
    so that ``1``, ``"1"`` and JSON ``null`` read differently."""
    if isinstance(value, Typed):
        return str(value)
    is_json = field.kind == "json" or field.python_type is JsonValue
    if is_json and not (value is None and field.nullable):
        indent = 2 if field.kind == "json" else None
        return jsontext.dumps(value, indent=indent, ensure_ascii=False)
    return input_text(value, zone)


def plain_control(field: FormField, value: Any, attrs: str, zone: tzinfo) -> Raw:
    """Inputs that are not selects."""
    text = escape(shown_text(field, value, zone))
    if field.kind == "readonly":
        return Raw(f'<input {attrs} value="{text}">')
    if field.kind == "checkbox":
        checked = " checked" if value else ""
        return Raw(f'<input type="checkbox" {attrs}{checked}>')
    multiline = isinstance(value, str) and ("\n" in value or "\r" in value)
    if field.kind in {"textarea", "json"} or multiline:
        # The HTML parser drops one leading newline inside <textarea>: add one so
        # a value that itself starts with a newline round-trips.
        return Raw(f"<textarea {attrs}>\n{text}</textarea>")
    mode = ' inputmode="decimal"' if field.kind == "number" else ""
    step = ' step="1"' if field.kind in {"datetime", "time"} else ""
    kind = INPUT_TYPES[field.kind]
    return Raw(f'<input type="{kind}"{mode}{step} {attrs} value="{text}">')


def collection_control(
    field: FormField, value: Any, error: str | None, options: Sequence[tuple[str, str]]
) -> Raw:
    if field.kind == "choices":
        return choices_control(field, value, error)
    return links_control(field, value, error, options)


def control(
    field: FormField,
    value: Any,
    error: str | None,
    options: Sequence[tuple[str, str]] | None = None,
    zone: tzinfo = UTC_ZONE,
) -> Raw:
    attrs = attributes(field, error)
    if field.kind in UNFILLED:
        return UNFILLED[field.kind](field, attrs)
    if field.kind in {"choices", "links"}:
        return collection_control(field, value, error, options or ())
    if field.kind == "enum":
        options = [(member.name, member.name) for member in field.python_type]
    if options is not None and (field.select or field.kind == "enum"):
        return select_control(field, value, attrs, options, zone)
    return plain_control(field, value, attrs, zone)


def render_field(
    templates: Templates,
    field: FormField,
    value: Any,
    error: str | None,
    options: Sequence[tuple[str, str]] | None = None,
    zone: tzinfo = UTC_ZONE,
) -> Raw:
    notes = []
    name = escape(field.id_prefix + field.name)
    if error:
        notes.append(f'<p class="hn-error" id="e-{name}">{escape(error)}</p>')
    help_parts = []
    if field.shown_only:
        help_parts.append("Not editable here.")
    if field.note:
        help_parts.append(escape(field.note))
    if help_parts:
        notes.append(f'<p class="hn-help" id="h-{name}">{" ".join(help_parts)}</p>')
    return templates.render(
        "field",
        name=field.id_prefix + field.name,
        label=field.label,
        control=control(field, value, error, options, zone),
        help=Raw("".join(notes)),
    )
