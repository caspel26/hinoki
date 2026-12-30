import asyncio
import os
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import datetime, tzinfo
from typing import Any, Literal, TypedDict
from uuid import UUID

NativeFailure = tuple[str, str, str | None, str | None, str | None]
NativeRows = tuple[list[dict[str, Any]], tuple[int, int, int] | None]

Param = (
    None
    | bool
    | int
    | float
    | str
    | bytes
    | UUID
    | datetime
    | dict[str, Any]
    | list[Any]
)
type Row = dict[str, Any]

def core_version() -> str: ...

class _ResponseObjectList:
    def __init__(
        self, fallback: Callable[[object], bool], item: Callable[[object], bool]
    ) -> None: ...
    def __call__(self, value: object) -> bool: ...

class _ResponseTypeList:
    def __init__(self, target: type, fallback: Callable[[object], bool]) -> None: ...
    def __call__(self, value: object) -> bool: ...
    def scan(self, value: object) -> int:
        """0 invalid, 1 valid and every item exactly ``target``, 2 valid otherwise."""

class Narrowed:
    """A Schema subclass instance seen as the Schema its position declares: its
    fields and computed values read as attributes, ``dump()`` gives those only,
    and ``isinstance`` answers the declared class. A field that holds a subclass
    instance reads as a ``Narrowed`` of the class its type declares."""

    def __init__(self, value: Any, declared: type) -> None:
        """``TypeError`` unless ``declared`` is a Schema class of ``value``."""
    def dump(
        self,
        *,
        include: Iterable[str] | None = None,
        exclude: Iterable[str] = (),
        exclude_unset: bool = False,
        by_alias: bool = True,
    ) -> dict[str, Any]: ...
    def __getattr__(self, name: str) -> Any: ...

class _ReturnGuide:
    def __init__(self, spec: tuple[str, Any]) -> None: ...
    def narrow(self, value: Any, view: bool = False) -> Any:
        """``value`` with every subclass of a declared Schema narrowed to it;
        with ``view`` an instance of exactly a declared Schema is a ``Narrowed``
        too (for a renderer that reads objects)."""

def all_exact(value: object, target: type) -> bool:
    """Whether ``value`` is a list whose items are all exactly of ``target``."""

CURSOR_MAX_TOKEN: int
"""Longest cursor token, in characters, that the native codec issues or accepts."""

class MemoryCache:
    """Native bounded byte cache with monotonic expiry and clock eviction."""

    def __init__(self, max_entries: int, max_bytes: int) -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def set(self, key: str, value: bytes, ttl_seconds: float) -> None: ...
    def delete(self, key: str) -> bool: ...
    def clear(self) -> None: ...
    def scan_keys(self, prefix: str, limit: int) -> list[str]: ...

class CompiledSchema:
    def validate(
        self,
        data: Any,
        construct: bool = True,
        use_aliases: bool = True,
        allow_naive_datetime: bool = False,
        skip_fields: list[str] = ...,
        input_bounds: bool | None = None,
    ) -> tuple[Any | None, list[tuple[str, str, str]]]: ...
    def coerce_text(self, data: Any, use_aliases: bool = True) -> Any: ...
    def decode_typed(self, raw: bytes) -> Any | None: ...
    def build(self, data: Any) -> Any: ...
    def build_text(self, data: Any) -> Any: ...
    def replace(self, instance: Any, changes: dict[str, Any]) -> Any | None: ...

class Pinned:
    """A per-class entry cached on the class it was built for; through another
    class it defers to ``fallback.__get__``."""

    def __init__(self, owner: Any, entry: Any, fallback: Any) -> None: ...
    def __get__(self, instance: Any, owner: Any = None) -> Any: ...

class NativeMethod:
    """``__copy__``, ``__deepcopy__``, ``__reduce__`` or ``__setstate__`` of a
    schema class, run in Rust over the names of its slots. ``kind`` is
    ``"copy"``, ``"deepcopy"``, ``"reduce"`` or ``"setstate"``; ``state`` lists
    every slot."""

    def __init__(self, kind: str, state: list[str]) -> None: ...
    def __call__(self, instance: Any, *arguments: Any) -> Any: ...
    def __get__(self, instance: Any, owner: Any = None) -> Any: ...

class NativeInit:
    """The constructor of a schema class: validates keyword arguments and writes
    them into the instance in Rust, or runs ``slow`` (the Python constructor)
    for anything it cannot vouch for. ``prepare()`` is called until it answers,
    and returns the compiled schema or ``None``."""

    def __init__(self, slow: Any, prepare: Any) -> None: ...
    def __call__(self, instance: Any, *args: Any, **kwargs: Any) -> None: ...
    def __get__(self, instance: Any, owner: Any = None) -> Any: ...
    @property
    def __wrapped__(self) -> Any: ...
    def __getattr__(self, name: str) -> Any: ...

def check_pattern(source: str) -> None: ...
def wire_text(value: Any) -> str | None: ...

class ModelPlan:
    def __init__(
        self, cls: Any, fields: list[tuple[str, bool, Any]], direct: bool = True
    ) -> None: ...
    def build(self, row: Any, extra: dict[str, Any] | None = None) -> Any: ...

type RawNestedPlan = tuple[str, str, str, list[tuple[str, str, str, bool]]]
type RawBridgeSpec = tuple[str, str, str, str, str]
type RawPrefetchPlan = tuple[
    str,
    str,
    list[str],
    str | None,
    list[tuple[str, bool]],
    RawBridgeSpec | None,
    str,
    str,
    list[tuple[str, str, str, bool]],
    int | None,
    str,
]

class _RowPlan:
    def __init__(
        self,
        columns: list[str],
        fields: list[tuple[str, str, str, bool]],
        nested: list[RawNestedPlan] = ...,
        prefetches: list[RawPrefetchPlan] = ...,
        key: tuple[str, str] | None = ...,
    ) -> None: ...

class _ProjectedRows:
    @property
    def len(self) -> int: ...
    @property
    def page_info(self) -> tuple[int, int, int] | None: ...
    def json_bytes(self) -> bytes: ...
    def rows(self) -> list[Row]: ...
    def prefetched_rows(self) -> dict[str, list[Row]]: ...

class _FilterPlan:
    """The declared client filters of one ``FilterSet``: checks a query string
    against the allow-list and returns typed values and conditions."""

    def __init__(
        self,
        fields: list[tuple[str, str, str, bool, list[str]]],
        search: list[str],
        ordering: list[str],
        max_in: int,
        max_text: int,
        max_search: int,
        ignore_unknown: bool = False,
        wire_names: list[tuple[str, str, str, str]] = ...,
    ) -> None: ...
    def parse(
        self, query: dict[str, list[str]], reserved: list[str]
    ) -> tuple[list[tuple[str, str, str]], FilterParsed | None]:
        """``(problems, parsed)``: ``problems`` holds ``(path, code, message)``
        and ``parsed`` is ``None`` unless it is empty."""

type FilterEntry = tuple[str, object, list[object] | None, object, object, bool | None]
type FilterCondition = tuple[str, str, list[object]]
type FilterParsed = tuple[
    list[FilterEntry],
    tuple[FilterCondition, ...],
    list[tuple[str, bool]] | None,
    str | None,
    bytes,
]

class _CursorCodec:
    """Signed keyset cursors for one ordering; ``ValueError("invalid" |
    "expired" | "unencodable")`` on a bad token or key."""

    def __init__(
        self, secret: bytes, fingerprint: bytes, ttl: int | None = None
    ) -> None: ...
    def decode(self, token: str, count: int) -> tuple[bool, list[Any]]: ...
    def encode(self, backward: bool, values: list[Any]) -> str: ...

class _ModelRows:
    def __init__(
        self,
        cls: type,
        columns: list[str],
        json_columns: list[str],
        timestamp_columns: list[str],
        snapshot_key: str,
    ) -> None: ...
    def joined(
        self,
        joins: list[tuple[str, _ModelRows, str, int, str]],
        store_key: str,
        missing: Callable[[Any], object],
    ) -> _ModelRows: ...
    def linked(self, alias: str, max_items: int) -> _ModelRows: ...

def read_stored_timestamp(text: str) -> datetime: ...

class _NativeWait:
    def __await__(self) -> Any: ...

def driving() -> bool: ...
def _drive(coro: Any, cancel_after: int | None = None) -> Any: ...
def _native_wait(millis: int, value: Any, fail: bool) -> _NativeWait: ...

class _NativeRun:
    def cancel(self) -> None: ...

class _NativeSteps:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None: ...

def run_native(
    coro: Any,
    on_done: Callable[[Any, BaseException | None, str | None], None],
    on_foreign: Callable[[Any, Any, Any, float | None, str | None], None],
    ctx: Any = None,
    deadline_ms: int | None = None,
    scheduler: Callable[[Any], Any] | _NativeSteps | None = None,
) -> _NativeRun: ...
def step_native_first(coro: Any, ctx: Any = None) -> tuple[int, Any]: ...
def continue_native(
    coro: Any,
    wait: Any,
    on_done: Callable[[Any, BaseException | None, str | None], None],
    on_foreign: Callable[[Any, Any, Any, float | None, str | None], None],
    ctx: Any = None,
    deadline_ms: int | None = None,
    scheduler: Callable[[Any], Any] | _NativeSteps | None = None,
) -> _NativeRun: ...
def handoff_batch[T](body: Callable[[], T]) -> T: ...

class _ClaimsAuth:
    def __init__(
        self,
        keys: list[tuple[str | None, str, bytes, bool]],
        issuer: str | None,
        audience: str | None,
        leeway: int,
        require_exp: bool,
        scope_claim: str,
        required: list[str],
        extra_claims: list[str] = ...,
        cookie: str | None = ...,
    ) -> None: ...

class _CrudPlan:
    def __init__(
        self,
        action: str,
        model_name: str,
        table: str,
        columns: list[str],
        primary_key: str,
        ordering: list[tuple[str, bool]],
        page_size: int,
        max_page_size: int,
        model_fields: list[tuple[str, str, bool]],
        model_defaults: list[tuple[str, str, str]],
        create_defaults: list[tuple[str, str, str]],
        update_defaults: list[tuple[str, str, str]],
        create_columns: list[str],
        update_columns: list[str],
        updated_at: str | None,
        read_schema: CompiledSchema,
        read_fields: list[tuple[str, str, str, bool]],
        create_schema: CompiledSchema | None = ...,
        update_schema: CompiledSchema | None = ...,
        validation_error: bytes = ...,
        auth: _ClaimsAuth | None = ...,
        owner: str | None = ...,
        scope: tuple[str, str, str | None] | None = ...,
        links: list[tuple[str, LinkSpec, tuple[str, str, str | None] | None]] = ...,
        filters: _FilterPlan | None = ...,
        soft_delete: str | None = ...,
    ) -> None: ...
    @property
    def scope_column(self) -> str | None: ...
    @property
    def action(self) -> str: ...
    @property
    def table(self) -> str: ...
    @property
    def dialects(self) -> list[str]: ...
    @property
    def validation_error_template(self) -> bytes: ...
    @property
    def update_columns(self) -> list[str]: ...
    def model_defaults(self) -> list[tuple[str, str, str | None]]: ...
    @property
    def create_defaults(self) -> list[tuple[str, str, str | None]]: ...
    def templates(self) -> list[tuple[str, str, str]]: ...
    def list_sql(
        self, dialect: str, page_size: int, offset: int
    ) -> tuple[str, list[int]]: ...

def dump_instance(
    value: Any,
    json_mode: bool,
    exclude: list[str] = ...,
    by_alias: bool = True,
) -> dict[str, Any]: ...
def dump_for_storage(value: Any) -> dict[str, Any]: ...
def dump_as(value: Any, declared: type) -> dict[str, Any] | None:
    """``value`` written as the schema class ``declared`` it derives from: that
    class's fields and computed values only, nested values narrowed by its field
    types; ``None`` when ``declared`` decides its own ``dump()``."""

def declared_dump(value: Any, declared: type) -> Any:
    """``declared.dump(value, include=<declared fields>)``: the ``dump()`` that
    ``declared`` overrides, run on ``value`` (an instance of a subclass) and
    restricted to the declared fields. ``TypeError`` when that ``dump()`` takes no
    ``include``."""

def serialize_instance(
    value: Any,
    include: list[str] | None,
    exclude: list[str],
    exclude_unset: bool,
    by_alias: bool,
) -> dict[str, Any]: ...
def compile_schemas(
    definitions: list[tuple[type, list[tuple[str, str, tuple[Any, ...], bool]], bool]],
    root: int,
    uuid_class: type,
    from_iso: Any,
    unset: Any,
    direct: (
        list[tuple[int, frozenset[str] | None, dict[str, Any], dict[str, Any]]] | None
    ) = None,
    computed_guides: list[tuple[str, Any] | None] | None = None,
    lax: list[int] | None = None,
    datetime_wire: tuple[
        tuple[bool | None, bool | None] | None,
        list[tuple[bool | None, bool | None] | None],
    ]
    | None = None,
) -> CompiledSchema: ...
def parse_query_string(
    raw: bytes, max_pairs: int, lossy: bool = False
) -> dict[str, list[str]]: ...
def set_lossy_query_enabled(on: bool) -> None: ...
def lossy_query_enabled() -> bool: ...
def parse_xml_body(raw: bytes, max_depth: int, max_elements: int) -> Any: ...
def encode_xml(value: Any, root: str = "response", item: str = "item") -> bytes: ...
def xml_name_ok(name: str) -> bool: ...
def parse_cookie_header(header: str) -> dict[str, str]: ...
def header_dict(headers: Sequence[Sequence[bytes]]) -> dict[str, str]: ...
def request_headers(
    headers: Sequence[Sequence[bytes]],
) -> tuple[dict[str, str], int]: ...
def response_headers(
    headers: list[tuple[bytes, bytes]],
    policy: list[tuple[bytes, bytes]],
    route_headers: Iterable[tuple[str, str]],
    request_id_name: bytes,
    request_id: bytes,
    allow_origin: bytes,
) -> tuple[list[tuple[bytes, bytes]], bool]: ...

class MultipartLimitError(ValueError): ...

def parse_multipart_body(
    raw: bytes, boundary: str, max_parts: int, max_part_bytes: int
) -> tuple[list[tuple[str, str]], list[tuple[str, str, str, bytes]]]: ...
def negotiate_media(accept: str, available: list[str]) -> int | None: ...
def hash_password(
    password: str, memory_kib: int, time_cost: int, lanes: int
) -> str: ...
def verify_password(password: str, stored: str) -> bool: ...
def password_needs_rehash(
    stored: str, memory_kib: int, time_cost: int, lanes: int
) -> bool: ...
def make_token(count: int) -> str: ...
def make_uuid7() -> bytes: ...
def constant_time_equal(a: bytes, b: bytes) -> bool: ...
def jwt_encode(claims: bytes, key: tuple[str | None, str, bytes, bool]) -> str: ...
def jwt_decode(
    token: str,
    keys: list[tuple[str | None, str, bytes, bool]],
    rules: tuple[int, int, str | None, str | None, bool],
) -> bytes: ...

class _JWTVerifier:
    def __init__(self, keys: list[tuple[str | None, str, bytes, bool]]) -> None: ...
    def verify(
        self, token: str, rules: tuple[int, int, str | None, str | None, bool]
    ) -> bytes: ...
    def verify_claims(
        self, token: str, rules: tuple[int, int, str | None, str | None, bool]
    ) -> dict[str, Any]: ...
    def verify_claims_now(
        self,
        token: str,
        leeway: int,
        issuer: str | None,
        audience: str | None,
        require_exp: bool,
    ) -> dict[str, Any]: ...

def extract_cookie(header: str, name: str) -> str | None: ...
def _jwt_unverified(token: str) -> tuple[str, str | None, dict[str, Any]]: ...
def _pem_key(text: str) -> tuple[str, bytes, bool]: ...
def _jwt_check_key(spec: tuple[str | None, str, bytes, bool]) -> None: ...
def _jwk_key(document: bytes, allowed: list[str]) -> tuple[str | None, str, bytes]: ...
def _jwks_keys(
    document: bytes, allowed: list[str], max_keys: int
) -> tuple[list[tuple[str | None, str, bytes]], list[str]]: ...
def _jwk_public(spec: tuple[str | None, str, bytes, bool]) -> str: ...
def decode_json(raw: bytes) -> Any: ...
def same_json(first: object, second: object) -> bool:
    """Whether two values Python calls equal are also the same JSON."""

def json_value_fault(value: object, path: str) -> tuple[str, str, str] | None:
    """``(path, code, message)`` of the first reason ``value`` is not a
    ``JsonValue``, or ``None`` when it is one."""

def json_object_fault(value: object, path: str) -> tuple[str, str, str] | None:
    """``(path, code, message)`` of the first reason ``value`` is not
    serializable as a ``JsonObject`` by ``JSONRenderer``, or ``None``."""

class JsonDecodeError(ValueError): ...

class JsonParam:
    def __init__(self, value: object) -> None: ...

class JsonWire:
    """Byte forms of JSON output, built once and passed to :func:`encode_json`:
    ``spaced`` writes ``", "`` and ``": "``, ``utc_z`` writes ``Z`` for a zero
    offset, ``millis`` truncates a fraction of a second to three digits,
    ``normalize_utc`` converts timezone-aware non-UTC datetimes to UTC."""

    spaced: bool
    utc_z: bool
    millis: bool
    normalize_utc: bool
    def __init__(
        self,
        spaced: bool = False,
        utc_z: bool = False,
        millis: bool = False,
        normalize_utc: bool = False,
    ) -> None: ...

def encode_json(
    value: Any,
    indent: int | None = None,
    sort_keys: bool = False,
    default: Callable[[Any], Any] | None = None,
    ensure_ascii: bool = False,
    wire: JsonWire | None = None,
) -> bytes: ...

class Router:
    def __init__(self) -> None: ...
    def add(self, method: str, template: str, action: int) -> None: ...
    def find(
        self, method: str, path: str
    ) -> tuple[int, dict[str, str]] | tuple[str, list[str]] | None: ...

class DatabaseError(Exception):
    constraint: str | None
    table: str | None
    sqlstate: str | None

class UniqueViolation(DatabaseError): ...
class ForeignKeyViolation(DatabaseError): ...
class NotNullViolation(DatabaseError): ...
class CheckViolation(DatabaseError): ...
class LockNotAvailable(DatabaseError): ...
class Deadlock(DatabaseError): ...

def configure_runtime(worker_threads: int) -> None: ...

class Transaction:
    async def fetch(self, sql: str, params: list[Param]) -> list[Row]: ...
    async def fetch_stored(self, sql: str, params: list[Param]) -> list[Row]: ...
    async def fetch_models(
        self, sql: str, params: list[Param], plan: _ModelRows
    ) -> list[Any]: ...
    async def fetch_page_models(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        plan: _ModelRows,
        concurrent: bool = False,
    ) -> tuple[list[Any], int]: ...
    async def fetch_page_rows(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        concurrent: bool = False,
    ) -> tuple[list[Row], int]: ...
    async def fetch_projected_list(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
    ) -> _ProjectedRows | list[Row]: ...
    async def fetch_projected_one(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        owner: Param | None = None,
    ) -> _ProjectedRows | list[Row] | str | None: ...
    async def fetch_projected_page(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        plan: _RowPlan,
        page: int,
        page_size: int,
        concurrent: bool = False,
    ) -> _ProjectedRows | tuple[list[Row], int]: ...
    async def _fetch_page_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        page_info: tuple[int, int, int],
    ) -> bytes | list[Row]: ...
    async def _fetch_cursor_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        codec: _CursorCodec,
        keys: list[str],
        limit: int,
        mode: int,
    ) -> bytes | tuple[list[Row], bool]: ...
    async def execute(self, sql: str, params: list[Param]) -> int: ...
    async def link_write(
        self,
        spec: LinkSpec,
        dialect: str,
        op: str,
        request: tuple[_LinkKey, list[_LinkKey]],
        scope: tuple[list[_RawJoin], list[_RawFilter], list[_RawSub]],
        owner_scope: tuple[list[_RawJoin], list[_RawFilter], list[_RawSub]]
        | None = None,
    ) -> tuple[str] | tuple[str, int] | tuple[str, list[_LinkKey], list[_LinkKey]]: ...
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...

class Database:
    @staticmethod
    async def connect(url: str, max_size: int = 8, wait_ms: int = 5000) -> Database: ...
    async def fetch(self, sql: str, params: list[Param]) -> list[Row]: ...
    async def fetch_stored(self, sql: str, params: list[Param]) -> list[Row]: ...
    async def fetch_models(
        self, sql: str, params: list[Param], plan: _ModelRows
    ) -> list[Any]: ...
    async def fetch_page_models(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        plan: _ModelRows,
        concurrent: bool = False,
    ) -> tuple[list[Any], int]: ...
    async def fetch_page_rows(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        concurrent: bool = False,
    ) -> tuple[list[Row], int]: ...
    async def fetch_projected_list(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
    ) -> _ProjectedRows | list[Row]: ...
    async def fetch_projected_one(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        owner: Param | None = None,
    ) -> _ProjectedRows | list[Row] | str | None: ...
    async def fetch_projected_page(
        self,
        rows_sql: str,
        rows_params: list[Param],
        count_sql: str,
        count_params: list[Param],
        plan: _RowPlan,
        page: int,
        page_size: int,
        concurrent: bool = False,
    ) -> _ProjectedRows | tuple[list[Row], int]: ...
    async def _fetch_page_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        page_info: tuple[int, int, int],
    ) -> bytes | list[Row]: ...
    async def _fetch_cursor_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        codec: _CursorCodec,
        keys: list[str],
        limit: int,
        mode: int,
    ) -> bytes | tuple[list[Row], bool]: ...
    async def execute(self, sql: str, params: list[Param]) -> int: ...
    async def begin(self) -> Transaction: ...
    async def begin_migration(self) -> Transaction: ...
    @property
    def dialect(self) -> str: ...
    def close(self) -> None: ...
    def status(self) -> tuple[int, int]: ...

def format_traceparent(trace_id: str, span_id: str, flags: int) -> str: ...
def new_span_id() -> str: ...
def new_trace_id() -> str: ...
def parse_traceparent(header: str) -> tuple[str, str, int] | None: ...
def resolve_trace_context(
    traceparent: str | None = None,
    tracestate: str | None = None,
) -> tuple[str, str, str | None, int, str | None]: ...
def sanitize_tracestate(header: str | None = None) -> str | None: ...
def compile_query(
    kind: str,
    table: str,
    *,
    columns: list[str] | None = None,
    filters: list[tuple[str, str, list[Any]]] | None = None,
    assignments: list[tuple[str, Any]] | None = None,
    returning: list[str] | None = None,
    order: list[tuple[str, bool]] | None = None,
    limit: int | None = None,
    offset: int | None = None,
    joins: list[_RawJoin] | None = None,
    keyset: tuple[list[tuple[str, bool]], list[Any]] | None = None,
    subfilters: list[_RawSub] | None = None,
    dialect: str = "postgres",
    linked: bool = False,
    lock: str | None = None,
    offsets: list[tuple[str, str, bool, Any]] | None = None,
) -> tuple[str, list[Any]]: ...
def compile_upsert(
    table: str,
    columns: list[str],
    rows: list[list[Any]],
    conflict_columns: list[str],
    update_columns: list[str],
    *,
    returning: list[str] | None = None,
    dialect: str = "postgres",
) -> tuple[str, list[Any]]: ...
def compile_aggregate(
    table: str,
    group_by: list[tuple[str, str, tuple[str, str | None] | None]],
    aggregates: list[tuple[str, str | None, str]],
    *,
    filters: list[tuple[str, str, list[Any]]] | None = None,
    joins: list[_RawJoin] | None = None,
    subfilters: list[_RawSub] | None = None,
    order: list[tuple[str, bool]] | None = None,
    limit: int | None = None,
    offset: int | None = None,
    dialect: str = "postgres",
) -> tuple[str, list[Any]]: ...

_RawJoin = tuple[str, str, str, str, bool, list[str], str | None]
_RawFilter = tuple[str, str, list[Any]]
# (table, selected column, joins, filters, subfilters)
_RawSelect = tuple[str, str, list[_RawJoin], list[_RawFilter], list["_RawSub"]]
# (outer column, negated, select)
_RawSub = tuple[str, bool, _RawSelect]
_LinkKey = int | str | UUID
_KeyEnd = tuple[str, str, str, str, int | None]

class LinkSpec:
    """Tables, columns and key types of one many-to-many relation; each end is
    ``(table, primary key, bridge column, "uuid" | "int" | "text", max length)``.
    ``target_live`` and ``owner_live`` are the soft-delete columns of the
    target and the owner, if they have one."""
    def __init__(
        self,
        bridge: str,
        bridge_pk: str,
        owner: _KeyEnd,
        target: _KeyEnd,
        max_items: int,
        declared_max: int | None = None,
        target_live: str | None = None,
        owner_live: str | None = None,
    ) -> None: ...

def coerce_link_keys(
    spec: LinkSpec, keys: list[Any], target: bool
) -> tuple[str, list[_LinkKey]] | tuple[str, int] | tuple[str]: ...

class Submission:
    @property
    def early(self) -> tuple[int, list[tuple[bytes, bytes]], bytes] | None: ...
    @property
    def wake(self) -> bool: ...
    def reply(self) -> tuple[int, list[tuple[bytes, bytes]], bytes] | None: ...
    def cancel(self) -> None: ...

class PreparedRequest:
    @property
    def method(self) -> str: ...
    @property
    def path(self) -> str: ...
    @property
    def query(self) -> bytes: ...
    @property
    def request_id(self) -> str: ...
    @property
    def id_ignored(self) -> bool: ...
    @property
    def action(self) -> int | None: ...
    @property
    def needs_headers(self) -> bool: ...
    @property
    def params(self) -> dict[str, str]: ...
    @property
    def prepared_path_params(self) -> dict[str, str] | None: ...
    @property
    def client(self) -> tuple[str, int] | None: ...
    @property
    def http_version(self) -> str: ...
    @property
    def headers(self) -> list[tuple[bytes, bytes]]: ...
    @property
    def header_dict(self) -> dict[str, str]: ...
    def header(self, name: str) -> str | None: ...
    def body(self, limit: int) -> Awaitable[bytes]: ...
    def _native_body(self, limit: int) -> Awaitable[bytes]: ...
    def _buffer_body(self, body: bytes) -> None: ...
    @property
    def native_handler(self) -> bool: ...
    @property
    def has_native_args(self) -> bool: ...
    @property
    def native_args(self) -> dict[str, object]: ...
    @property
    def native_principal(self) -> tuple[str, list[str], dict[str, Any]] | None: ...
    @property
    def native_error(
        self,
    ) -> (
        tuple[
            str,
            str,
            str | None,
            list[tuple[str, str, str, str, str | None, str | None]],
        ]
        | None
    ): ...
    def _take_native_failure(self) -> NativeFailure | None: ...
    def _set_native_failure(
        self,
        kind: str,
        message: str,
        constraint: str | None = ...,
        table: str | None = ...,
        sqlstate: str | None = ...,
    ) -> None: ...
    def _take_native_rows(self) -> NativeRows | None: ...
    def _set_native_rows(
        self,
        rows: list[dict[str, Any]],
        page_info: tuple[int, int, int] | None = ...,
    ) -> None: ...
    def respond(
        self, status: int, headers: list[tuple[bytes, bytes]], body: bytes
    ) -> bool: ...
    def respond_final(
        self, status: int, headers: list[tuple[bytes, bytes]], body: bytes
    ) -> bool: ...
    def respond_final_json(
        self,
        status: int,
        headers: list[tuple[bytes, bytes]] | None,
        value: object,
        strict: bool = False,
    ) -> bool: ...
    def respond_routed(
        self,
        status: int,
        headers: list[tuple[bytes, bytes]],
        body: bytes,
        route_headers: Sequence[tuple[str, str]],
    ) -> bool: ...
    def respond_stream(
        self,
        status: int,
        headers: list[tuple[bytes, bytes]],
        route_headers: Sequence[tuple[str, str]],
        idle_timeout: float | None = ...,
        keepalive: float | None = ...,
        length: int | None = ...,
    ) -> ResponseSink | None:
        """Answer with the head now and the body from the returned sink.

        `None` when the request was already answered or nobody is waiting.
        Without `length` the body is chunked (HTTP/1.1) or ends with the stream
        (HTTP/2); with it the body must be exactly that long. Raises
        `ValueError` for a bodyless status (204, 304) or a timer that is not a
        positive number. `idle_timeout` and `keepalive` (seconds) are enforced
        by the Rust connection task: the first cuts the response when the
        producer sends nothing for that long, the second sends an SSE comment
        after that much silence.
        """

    def respond_file(
        self,
        status: int,
        headers: list[tuple[bytes, bytes]],
        route_headers: Sequence[tuple[str, str]],
        path: str | os.PathLike[str],
    ) -> bool:
        """Answer with the file at `path`; its size is the `content-length`.

        The connection opens and reads the file in Rust. A missing or
        non-regular file answers 404, any other failure 500. Raises
        `ValueError` for a bodyless status.
        """

    def accept_websocket(
        self,
        subprotocol: str | None = None,
        headers: list[tuple[bytes, bytes]] = ...,
    ) -> WebSocket | None:
        """Accept the handshake of a WebSocket request (method `"WS"`).

        The connection answers 101 with the negotiated `subprotocol` (one the
        client offered) and `headers`, then carries messages through the
        returned object. `None` when the request was already answered or nobody
        is waiting.
        """

class WebSocketSpec:
    """A WebSocket route and the limits Rust enforces on its connections."""

    def __init__(
        self,
        path: str,
        origins: list[bytes],
        max_message: int,
        queue: int,
        ping_interval: float | None,
        pong_timeout: float,
        idle_timeout: float | None,
        close_timeout: float,
        write_timeout: float,
    ) -> None: ...
    @property
    def path(self) -> str: ...

class WebSocket:
    """One open WebSocket: whole messages through two bounded queues.

    Framing, ping and pong, close, size limits and the timers run in Rust.
    """

    def receive(self) -> Awaitable[tuple[str, str | bytes] | None]:
        """`("text", str)` or `("bytes", bytes)`; `None` once the connection is
        closed and everything it delivered was read."""

    def send_text(self, text: str) -> Awaitable[bool]:
        """Queue a text message, waiting for room; `False` once closed."""

    def send_bytes(self, data: bytes) -> Awaitable[bool]:
        """Queue a binary message, waiting for room; `False` once closed."""

    def close(self, code: int = 1000, reason: str = "") -> Awaitable[bool]:
        """Close after the messages queued before it. `ValueError` for a code
        that cannot be sent; `False` when the connection is closed already."""

    @property
    def closed(self) -> tuple[int, str] | None:
        """`(code, reason)` once the connection ended, else `None`."""

class ResponseSink:
    """The producer's end of a streamed response.

    A piece is accepted only while the channel has room, so a producer sees
    backpressure as `False`. The Rust side does the framing, the idle and
    keep-alive timers and the writes; the producer that calls this is Python.
    """

    def try_send(self, data: bytes) -> bool:
        """Queue `data`; `False` when full or the response is closed. Never blocks."""

    def ready(self) -> Awaitable[bool]:
        """`True` once `try_send` can take a piece, `False` if closed."""

    def closed(self) -> Awaitable[bool]:
        """Wait for the end of the response.

        Resolves `True` when the client went away. It resolves `False` when
        `finish` or `abort` closed the response first, so `False` does not mean
        the client is gone. It does not resolve while the client is connected
        and the response open.
        """

    def finish(self) -> None:
        """End the body as complete. Idempotent."""

    def abort(self) -> None:
        """End the body as truncated (HTTP/1.1 closes, HTTP/2 resets)."""

class FileLookupBusy(Exception):
    """Every place for a file lookup is taken (`locate_file` fails at once)."""

def locate_file(
    path: str | os.PathLike[str], root: str | os.PathLike[str] | None = ...
) -> Awaitable[tuple[str, int] | None]:
    """The real path and size of the regular file `path` names.

    Symbolic links are followed; with `root` (a relative `path` is taken from
    it) the real path must lie inside the real `root`. Resolves `None` when
    there is no such file. The lookup runs on a blocking thread; at most 32 run
    at once in the process and the next one raises `FileLookupBusy`.
    """

class StaticDirectoryError(ValueError):
    """The directory of a static mount cannot be served."""

class StaticManifest:
    """The files of a directory to serve, read once when it is built.

    Keys are `/`-joined relative paths, byte for byte. Dotfiles, names that are
    not portable (Windows names, `\\`, `:` and other reserved characters,
    a trailing `.` or space, names that are not UTF-8) and links that leave the
    directory, name a directory or reach a dotfile are not served. Raises
    `StaticDirectoryError` for a missing directory, a path that is not one,
    the file system root, or more than 20,000 files.
    """

    def __init__(self, directory: str | os.PathLike[str]) -> None: ...
    @property
    def root(self) -> str:
        """The real path of the served directory."""

    def token(self, name: str) -> str | None:
        """The validator token of `name` when the manifest was built."""

    def __len__(self) -> int: ...
    def __contains__(self, name: str) -> bool: ...

def static_answer(
    manifest: StaticManifest,
    tail: str,
    method: str,
    if_none_match: str | None = ...,
    if_modified_since: str | None = ...,
    version: str | None = ...,
    *,
    private: bool,
) -> Awaitable[tuple[int, list[tuple[str, str]], str | None]]:
    """The answer for the file `tail` names: `(404, [], None)` when it is not
    served or is gone, `(304, validators, None)`, or `(200, headers, real_path)`.
    `private` (the mount has an access policy) sends `private` caching.

    The file is opened on a blocking thread; at most 64 opens run at once in the
    process and the next one raises `FileLookupBusy`.
    """

def _static_places(limit: int) -> int:
    """Test hook: set the number of static file places; returns the old one."""

def content_disposition(filename: str) -> str:
    """The `content-disposition: attachment` value for a download.

    The name gets an ASCII fallback, and the exact UTF-8 name when they differ.
    Raises `ValueError` for an empty name or one with `/` or a control character.
    """

def storage_disposition(disposition: str, filename: str, content_type: str) -> str:
    """The `content-disposition` value of a stored file served as `content_type`.

    `inline` is kept only for image/png, image/jpeg, image/gif, image/webp,
    image/avif, application/pdf and text/plain; any other type is downgraded to
    `attachment`. An empty `filename` sends no name. Raises `ValueError` for an
    unknown disposition or a name `content_disposition` refuses.
    """

class Tally:
    """Holds a streamed body to the `content-length` its head declared."""

    def __init__(self, length: int | None = ...) -> None: ...
    def fit(self, piece: bytes) -> bytes:
        """The part of `piece` that fits in the declared length (all of it
        without a length); `over` turns `True` when some did not."""

    @property
    def over(self) -> bool:
        """A piece went past the declared length."""

    @property
    def short(self) -> bool:
        """Fewer bytes than declared were sent; `False` without a length."""

class StreamLimit:
    """The places a worker has for open streamed responses, counted in Rust."""

    def __init__(self, limit: int) -> None:
        """Raises `ValueError` for a limit below 1."""

    @property
    def open(self) -> int:
        """The streams that hold a place now."""

    @property
    def limit(self) -> int: ...
    def acquire(self) -> StreamPermit | None:
        """Take a place, or `None` when the worker is full."""

class StreamPermit:
    """One place of a `StreamLimit`; a dropped permit gives it back too."""

    def release(self) -> None:
        """Give the place back. Idempotent."""

def sse_frame(
    data: str | None = ...,
    event: str | None = ...,
    id: str | None = ...,
    retry: int | None = ...,
    comment: str | None = ...,
) -> bytes:
    """One server-sent event as wire bytes.

    Raises `ValueError` for an `event` or `id` with CR, LF or NUL, or when no
    field is set. Line breaks in `data` and `comment` become separate lines.
    """

class BodyReadError(Exception): ...

RouteSpec = tuple[
    int,
    str,
    str,
    bool,
    bool,
    list[str],
    int,
    list[tuple[str, str]],
    bool,
    bool,
    tuple[bool, list[tuple[str, str, bool, str]]],
    _CrudPlan | None,
]

class _DirectDispatch:
    def __init__(
        self,
        routes: list[tuple[int, Callable[..., Any], int, bool, bool, bool]],
        native_context: Callable[[str], Any],
        on_checked: Callable[[PreparedRequest, int, Any, Any, bool], None],
        on_suspend: Callable[[PreparedRequest, int, Any, int, Any, Any], None],
        on_error: Callable[[PreparedRequest, int, Any, BaseException], None],
        fallback: Callable[[PreparedRequest], None],
    ) -> None: ...

# A scope's full and ``security_headers=False`` policies, each ``(http, https)``.
_PolicyPairs = tuple[
    tuple[list[tuple[bytes, bytes]], list[tuple[bytes, bytes]]],
    tuple[list[tuple[bytes, bytes]], list[tuple[bytes, bytes]]],
]

class ServerCore:
    def __init__(
        self,
        routes: list[RouteSpec],
        early_bodies: list[tuple[str, int, bytes, list[tuple[bytes, bytes]]]],
        policies: tuple[list[tuple[bytes, bytes]], list[tuple[bytes, bytes]]],
        request_id_name: bytes,
        request_id_prefix: str,
        limits: tuple[int, int, int, int] = ...,
        queue_capacity: int = 4096,
        request_timeout_ms: int = 30000,
        trust_request_id: bool = False,
        python_paths: list[str] = ...,
        cors: (
            tuple[bool, list[bytes], bool, bytes, list[tuple[bytes, bytes]]] | None
        ) = None,
        trusted_proxies: list[str] = ...,
        startup_path: str | None = None,
        startup_body: bytes = ...,
        hosts: tuple[list[bytes], list[bytes]] | None = None,
        redirect_https: bool = False,
        static_pages: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = ...,
        route_auth: list[tuple[int, _ClaimsAuth, bytes | None]] = ...,
        route_cors: list[
            tuple[int, tuple[bool, list[bytes], bool, bytes, list[tuple[bytes, bytes]]]]
        ] = ...,
        websockets: list[WebSocketSpec] = ...,
        ws_connections: int = 1000,
        error_formatter_statuses: list[int] | None = ...,
        trust_forwarded_host: bool = False,
        host_exempt: list[str] = ...,
        read_forwarded: bool = False,
        route_answers: list[tuple[int, bool, bool]] = ...,
        bare_policies: tuple[
            list[tuple[bytes, bytes]], list[tuple[bytes, bytes]]
        ] = ...,
        headless: list[int] = ...,
        static_mounts: list[tuple[int, StaticManifest]] = ...,
        scoped_policies: list[tuple[int, _PolicyPairs]] = ...,
        status_policies: list[tuple[int, _PolicyPairs]] = ...,
        host_refusal_policies: tuple[
            list[tuple[bytes, bytes]], list[tuple[bytes, bytes]]
        ]
        | None = ...,
    ) -> None: ...
    def trusts(self, address: str) -> bool: ...
    def set_ready(self, ready: bool) -> None: ...
    def _disarm_route_auth(self, action: int) -> None: ...
    def _set_inline_lane(self, lane: Any, actions: Sequence[int]) -> None: ...
    def _set_constants(self, pages: Sequence[tuple[int, int, bytes]]) -> None: ...
    def _clear_inline_lane(self) -> None: ...
    def _attach_database(self, database: Database) -> None: ...
    def _detach_database(self) -> bool: ...
    def _database_attached(self) -> bool: ...
    def _arm_crud(self, action: int) -> bool: ...
    def _disarm_crud(self, action: int) -> bool: ...
    def _disarm_crud_plans(self) -> None: ...
    def _crud_armed(self, action: int) -> bool: ...
    @property
    def _native_in_flight(self) -> int: ...
    def _drain_native(self, timeout_ms: int) -> Awaitable[int]: ...
    def take_ignored_ids(self) -> int: ...
    @property
    def ready(self) -> bool: ...
    @property
    def pending(self) -> int: ...
    @property
    def in_flight(self) -> int: ...
    def drain(self, max: int) -> list[PreparedRequest]: ...
    def drain_dispatch(self, max: int, dispatch: _DirectDispatch) -> bool: ...
    def submit(
        self,
        method: str,
        path: str,
        query: bytes,
        headers: list[tuple[bytes, bytes]],
        trusted: bool = False,
        https: bool = False,
    ) -> Submission: ...

class EventMetrics:
    def record(self, slot: int, outcome: int, seconds: float) -> None: ...

class MailMetrics: ...

class RateLimitMetrics:
    def record(self, decision: str) -> None: ...

class RateLimitUnavailable(RuntimeError): ...

class RateRule:
    def __init__(
        self,
        limit: int,
        window_s: int,
        cost: int,
        unknown_factor: int,
        fail_open: bool,
    ) -> None: ...

class RateDecision:
    @property
    def allowed(self) -> bool: ...
    @property
    def limit(self) -> int: ...
    @property
    def remaining(self) -> int: ...
    @property
    def reset(self) -> int: ...
    @property
    def retry_after(self) -> int: ...
    @property
    def failed_open(self) -> bool: ...

class RateLimiter:
    @staticmethod
    def database(
        db: Database, table: str, max_rows: int, timeout_ms: int, sweep_every: int
    ) -> RateLimiter: ...
    @staticmethod
    def memory(max_rows: int, sweep_every: int) -> RateLimiter: ...
    @staticmethod
    def redis(client: RedisClient, prefix: str, timeout_ms: int) -> RateLimiter: ...
    def acheck(
        self,
        rule: RateRule,
        route: str,
        target: tuple[int, str | None],
        tenant: str | None = None,
        now_us: int | None = None,
    ) -> Awaitable[RateDecision]: ...
    def check(
        self,
        rule: RateRule,
        route: str,
        target: tuple[int, str | None],
        tenant: str | None = None,
        now_us: int | None = None,
    ) -> RateDecision: ...
    def attach_metrics(self, metrics: RateLimitMetrics) -> None: ...

type _ShapeNode = (
    Literal["s"] | tuple[Literal["l"], _ShapeNode] | tuple[Literal["x"], str] | _Shape
)
type _Shape = dict[str, _ShapeNode]

class MailTemplate:
    def __init__(
        self,
        name: str,
        subject: str,
        html: str,
        text: str | None = None,
        shape: _Shape | None = None,
        layout_html: str | None = None,
        layout_text: str | None = None,
    ) -> None: ...
    def render(self, context: object) -> tuple[str, str, str]: ...

def parse_dotenv(text: str) -> list[tuple[str, str]]: ...
def is_host_pattern(entry: str) -> bool: ...
def is_valid_origin(entry: str) -> bool: ...
def is_http_token_str(entry: str) -> bool: ...
def is_media_rule(rule: str) -> bool: ...
def validate_storage_key(key: str) -> bool: ...
def normalize_content_type(value: str) -> str: ...
def new_storage_key() -> str: ...

class NativeMemoryStorage:
    def __init__(self, max_file_bytes: int, max_total_bytes: int) -> None: ...
    def save(
        self,
        content: bytes,
        content_type: str,
        filename: str,
        max_bytes: int | None = None,
    ) -> tuple[str, int, str, str, str]: ...
    def read(self, key: str, max_bytes: int | None = None) -> bytes: ...
    def metadata(self, key: str) -> tuple[str, int, str, str, str]: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> bool: ...

def html_escape(text: str) -> str: ...
def template_placeholders(source: str) -> list[tuple[str, bool]]: ...

class AdminTemplate:
    def __init__(self, source: str) -> None: ...
    def render(self, values: dict[str, Any], raw_type: type[Any]) -> str: ...

class UiTemplate:
    """A component template checked against its html context; a refused one
    raises ``ValueError(reason, line, column, name)``."""

    def __init__(self, source: str) -> None: ...
    def placeholders(self) -> list[tuple[str, Literal["text", "url", "slot"]]]: ...
    def render(
        self, values: dict[str, str], raw_type: type[str]
    ) -> tuple[str, list[str]]: ...

class PageTemplate:
    """The page components of one renderer: every source compiled under the
    profile of its level's kind (``"component"``, ``"override"``,
    or ``"theme"``; Hinoki's own markup is an ``"override"`` level) and composed
    through the
    levels, top first. A refused set
    raises ``hinoki.ui.TemplateError`` whose ``problems`` are ``(template,
    code, line, column, message)``; a malformed set of levels raises
    ``ValueError``."""

    def __init__(
        self,
        levels: list[tuple[str, str, list[tuple[str, str, str]]]],
        *,
        blocks: dict[str, list[str]] | None = None,
        legacy: dict[str, tuple[str, list[tuple[str, str, str, bool]]]] | None = None,
    ) -> None: ...
    def calls(
        self,
    ) -> list[tuple[str, int, int, int, str, int, list[str]]]: ...
    def parameters(self, name: str) -> list[tuple[str, bool]]: ...
    def render(
        self,
        name: str,
        values: dict[str, object],
        block_type: type[str],
        timezone: tzinfo,
    ) -> tuple[str, list[str]]: ...
    def html[R: str](
        self,
        name: str,
        values: dict[str, object],
        block_type: type[str],
        timezone: tzinfo,
        result: type[R],
    ) -> R:
        """``render``, returning ``result(html)``; each replaced address is
        reported to ``hinoki.ui.templates.unsafe_urls``."""
    def legacy[R: str](
        self, legacy: str, values: dict[str, Any], raw: type[R], timezone: tzinfo
    ) -> R | None:
        """The component the legacy file name ``legacy`` stands for, rendered
        from the legacy values (``legacy=`` of the constructor maps each to a
        parameter: text as ``str()`` shows it, html only as ``raw``, data as
        given, a flag as the truth of its legacy value); ``None`` when no
        component stands for it."""

def component_file_name(name: str) -> str:
    """The component a file of a templates directory defines, from its name
    relative to the directory (``components/Badge.html`` is ``Badge``); a name
    outside the grammar raises ``ValueError``."""

def theme_file_name(name: str, stylesheet: bool) -> None:
    """Validate a relative stylesheet or asset name in a directory theme."""

def append_recent(path: str, batch: list[str], max_bytes: int) -> None: ...
def read_recent(path: str, limit: int) -> list[dict[str, Any]]: ...
def validate_cache_key(value: str, prefix: str = "") -> str: ...
def validate_cache_ttl(value: object) -> float: ...

class RedisClient:
    def __init__(
        self,
        url: str,
        *,
        tls: bool | None = None,
        pool_size: int = 8,
        timeout: float = 2.0,
    ) -> None: ...
    async def aclose(self) -> None: ...
    async def get_bytes(self, key: str) -> bytes | None: ...
    async def set_bytes(self, key: str, value: bytes, ttl_ms: int) -> None: ...
    async def set_bytes_when(
        self, key: str, value: bytes, ttl_ms: int, mode: str = ""
    ) -> bool: ...
    async def exists(self, key: str) -> bool: ...
    async def expire(self, key: str, ttl_ms: int) -> bool: ...
    async def update_hash(self, key: str, flat: list[str]) -> bool: ...
    async def replace_bytes(
        self, key: str, expected: bytes | None, value: bytes, ttl_ms: int
    ) -> bool: ...
    async def eval_script(
        self, script: bytes, keys: list[bytes], args: list[bytes]
    ) -> object: ...
    async def publish(self, channel: str, message: bytes) -> int: ...
    async def scan_keys(self, prefix: str, limit: int) -> list[str]: ...
    async def delete(self, key: str) -> bool: ...
    async def pop_bytes(
        self, key: str, max_value_bytes: int = ...
    ) -> tuple[bool, bytes | None]: ...
    async def ttl(self, key: str) -> float | None: ...
    async def ping(self) -> bool: ...
    async def set_hash(self, key: str, flat: list[str], ttl_ms: int) -> None: ...
    async def get_hash(self, key: str) -> list[bytes] | None: ...
    async def pop_hash(self, key: str) -> list[bytes] | None: ...

def parse_redis_url(
    url: str, *, tls: bool | None = None
) -> tuple[str, int, str | None, str | None, int, bool]: ...
def encode_resp_command(args: list[object]) -> bytes: ...
def parse_resp_reply(data: bytes) -> object: ...

class HTTPClientError(Exception): ...
class ClientTimeoutError(HTTPClientError): ...
class ClientConnectError(HTTPClientError): ...
class ClientTLSError(HTTPClientError): ...
class ClientResponseTooLargeError(HTTPClientError): ...
class ClientRedirectError(HTTPClientError): ...
class ClientProtocolError(HTTPClientError): ...

class NativeHTTPClient:
    def __init__(
        self,
        base_url: str | None = None,
        default_headers: list[tuple[str, str]] = ...,
        connect_timeout_ms: int = 5_000,
        read_timeout_ms: int = 30_000,
        total_timeout_ms: int = 60_000,
        retry_attempts: int = 1,
        retry_statuses: list[int] = ...,
        retry_methods: list[str] = ...,
        max_per_origin: int = 16,
        follow_redirects: bool = False,
        max_redirects: int = 5,
        max_response_bytes: int = ...,
        tls_cert: str | None = ...,
        tls_key: str | None = ...,
        tls_ca: str | None = ...,
        tls_verify: bool = ...,
        allow_private_addresses: bool = False,
    ) -> None: ...
    async def request(
        self,
        method: str,
        url: str,
        headers: list[tuple[str, str]] = ...,
        body: bytes = b"",
        host: str | None = None,
        connect_timeout_ms: int | None = None,
        read_timeout_ms: int | None = None,
        total_timeout_ms: int | None = None,
        retry_attempts: int | None = None,
        retry_statuses: list[int] | None = None,
        retry_methods: list[str] | None = None,
        follow_redirects: bool | None = None,
        max_response_bytes: int | None = None,
    ) -> tuple[int, list[tuple[str, str]], bytes, str]: ...
    async def close(self) -> None: ...

def prepare_request(
    base_url: str | None,
    url: str,
    default_headers: list[tuple[str, str]],
    headers: list[tuple[str, str]],
) -> tuple[str, list[tuple[str, str]]]: ...
def redact_url_text(raw: str) -> str: ...
def redact_header_text(name: str, value: str) -> str: ...

class NativeMemorySessionStore:
    def __init__(self, max_sessions: int) -> None: ...
    def load(
        self, token_hash: str
    ) -> tuple[bytes, int, int, int, int, str | None] | None: ...
    def save(
        self,
        token_hash: str,
        data_json: bytes,
        created_us: int,
        expires_us: int,
        idle_expires_us: int,
        last_seen_us: int,
        subject: str | None,
        now_us: int,
    ) -> None: ...
    def touch(
        self, token_hash: str, idle_expires_us: int, last_seen_us: int
    ) -> bool: ...
    def delete(self, token_hash: str) -> None: ...
    def delete_by_subject(self, subject: str) -> int: ...
    def purge_expired(self, now_us: int) -> int: ...
    def record_keys(self) -> list[str]: ...
    def revoked_keys(self) -> list[str]: ...

def fnmatch_case(text: str, pattern: str) -> bool: ...
def validate_waiver(
    index: int, raw: dict[str, Any]
) -> tuple[str, str, str, str, Any]: ...
def openapi_breaking_changes(old_json: bytes, new_json: bytes) -> list[str]: ...
def migration_quote(name: str, dialect: str = "postgres") -> str: ...
def migration_index_name(
    table: str, columns: list[str], dialect: str = "postgres"
) -> str: ...
def migration_foreign_key_name(
    table: str, column: str, dialect: str = "postgres"
) -> str: ...
def migration_dialect_type(state_type: str, dialect: str) -> str: ...
def migration_creation_order(tables_json: str) -> list[str]: ...
def migration_check_references(
    state_json: str, external_json: str | None = None
) -> None: ...
def migration_check_constraint_names(tables_json: str) -> None: ...
def migration_create_table_sql(
    name: str, spec_json: str, dialect: str = "postgres"
) -> str: ...
def migration_foreign_key_sql(
    table: str, column: str, state_json: str, dialect: str = "postgres"
) -> str: ...
def migration_alter_column(
    table: str,
    name: str,
    old_json: str,
    new_json: str,
    dialect: str = "postgres",
) -> list[tuple[str, str, str]]: ...
def migration_table_changes(
    table: str, old_json: str, new_json: str, dialect: str = "postgres"
) -> list[tuple[str, str, str]]: ...
def migration_sqlite_rebuild_warnings(old_json: str, new_json: str) -> list[str]: ...
def migration_diff(
    old_json: str, new_json: str, dialect: str = "postgres"
) -> list[tuple[str, str, str]]: ...
def migration_validate_state(state: object, filename: str) -> dict[str, Any]: ...
def migration_statements(text: str) -> list[str]: ...
def migration_render(title: str, operations: list[tuple[str, str, str]]) -> str: ...
def migration_auto_name(description: str) -> str: ...
def describe_template_error(
    template: str,
    problems: Sequence[tuple[str, str | None, int | None, int | None, str | None]],
    truncated: bool,
) -> str: ...
def template_reasons() -> list[str]: ...
def template_limits() -> list[tuple[str, int]]: ...
def validate_mail_layout(name: str, html: str, text: str | None = None) -> None: ...

class _MailMessage(TypedDict):
    sender: tuple[str, str | None]
    to: list[tuple[str, str | None]]
    cc: list[tuple[str, str | None]]
    bcc: list[tuple[str, str | None]]
    reply_to: list[tuple[str, str | None]]
    subject: str
    text: str | None
    html: str | None
    attachments: list[tuple[str, str, bytes]]
    inline_images: list[tuple[str, str, bytes, str | None]]
    headers: list[tuple[str, str]]

class Mailer:
    def __init__(self, options: dict[str, object]) -> None: ...
    def validate(self, message: _MailMessage) -> Awaitable[None]: ...
    def send(
        self, message: _MailMessage
    ) -> Awaitable[tuple[str, list[str], int, bytes | None]]: ...
    def check(self) -> Awaitable[None]: ...
    def refuse(self, kind: str) -> None: ...
    def close(self) -> Awaitable[None]: ...
    def stats(self) -> tuple[int, int, int, int, int]: ...
    def attach_metrics(self, metrics: MailMetrics) -> bool: ...

class KisoServer:
    @staticmethod
    def start(
        core: ServerCore,
        host: str,
        port: int,
        max_connections: int = 10000,
        header_read_timeout: float = 10.0,
        shutdown_timeout: float = 10.0,
        max_header_bytes: int = 32768,
        body_read_timeout: float = 10.0,
        fd: int | None = None,
        write_timeout: float = 30.0,
        tls_cert: str | None = None,
        tls_key: str | None = None,
        http2: bool = False,
        access_log: str | None = None,
        access_log_skip: Sequence[str] | None = None,
        access_log_slow_ms: float | None = None,
        access_log_sink: Callable[[Sequence[str]], None] | None = None,
        server_timing: bool = False,
        compression: dict[str, object] | None = None,
        metrics: dict[str, object] | None = None,
        reuse_port: bool = False,
    ) -> KisoServer: ...
    def event_metrics(self) -> EventMetrics | None: ...
    def mail_metrics(self) -> MailMetrics | None: ...
    def rate_limit_metrics(self) -> RateLimitMetrics | None: ...
    @property
    def port(self) -> int: ...
    @property
    def wake_fd(self) -> int: ...
    def clear_wake(self) -> bool: ...
    def shutdown(self) -> Awaitable[int]: ...

class WsgiCall:
    @property
    def method(self) -> str: ...
    @property
    def path(self) -> str: ...
    @property
    def query(self) -> bytes: ...
    @property
    def headers(self) -> list[tuple[bytes, bytes]]: ...
    @property
    def client(self) -> tuple[str, int]: ...
    @property
    def secure(self) -> bool: ...
    @property
    def http_version(self) -> str: ...
    @property
    def body(self) -> bytes: ...
    def start(self, status: int, headers: list[tuple[bytes, bytes]]) -> bool: ...
    def send(self, chunk: bytes) -> bool: ...
    def abort(self) -> None: ...
    def finish(self) -> None: ...

class WsgiServer:
    @staticmethod
    def start(
        bridge: Callable[[WsgiCall], None],
        host: str,
        port: int,
        threads: int = 8,
        queue: int = 64,
        max_body_bytes: int = 1048576,
        request_timeout: float = 30.0,
        max_connections: int = 10000,
        header_read_timeout: float = 10.0,
        shutdown_timeout: float = 10.0,
        max_header_bytes: int = 32768,
        body_read_timeout: float = 10.0,
        fd: int | None = None,
        write_timeout: float = 30.0,
        tls_cert: str | None = None,
        tls_key: str | None = None,
        http2: bool = False,
        access_log: str | None = None,
        access_log_skip: Sequence[str] | None = None,
        access_log_slow_ms: float | None = None,
        access_log_sink: Callable[[Sequence[str]], None] | None = None,
        server_timing: bool = False,
        compression: dict[str, object] | None = None,
        metrics: dict[str, object] | None = None,
        reuse_port: bool = False,
    ) -> WsgiServer: ...
    @property
    def port(self) -> int: ...
    def shutdown(self) -> int: ...

def sha256_hex(text: str) -> str: ...
def hmac_sha256_hex(key: bytes, message: bytes) -> str: ...
def hmac_sha256_verify(key: bytes, message: bytes, expected: str) -> bool: ...
def csrf_mac(key: bytes, subject: str, nonce: str) -> str: ...
def csrf_mint(key: bytes, subject: str) -> str: ...
def csrf_verify(key: bytes, token: str, subject: str) -> bool: ...
def totp_code(
    secret: bytes, step: int, digits: int = 6, algorithm: str = "SHA1"
) -> str: ...
def totp_match(
    secret: bytes,
    now_step: int,
    window: int,
    given: str,
    digits: int = 6,
    algorithm: str = "SHA1",
) -> int | None: ...
def aead_seal(key: bytes, aad: bytes, plaintext: bytes) -> bytes: ...
def aead_open(key: bytes, aad: bytes, sealed: bytes) -> bytes: ...
def gcm_encrypt(key: bytes, plaintext: bytes, aad: bytes) -> bytes: ...
def gcm_decrypt(key: bytes, sealed: bytes, aad: bytes) -> bytes: ...
def image_info(
    content: bytes, max_side: int, max_pixels: int, orient: bool
) -> tuple[str, int, int]: ...
def image_png(
    content: bytes,
    max_side: int,
    max_pixels: int,
    orient: bool,
    longest: int | None,
    square: bool,
) -> bytes: ...
def phone_parse(
    number: str, region: str | None = None
) -> tuple[int, str, bool] | None: ...
def qr_text(text: str, level: str) -> tuple[int, str, bytes]: ...
def qr_bytes(data: bytes, level: str) -> tuple[int, str, bytes]: ...
def encode_header(name: str, value: str) -> tuple[bytes, bytes]: ...
def checked_headers(
    headers: dict[str, str],
) -> tuple[list[tuple[bytes, bytes]], list[str]]: ...
def set_cookie_header(
    name: str,
    value: str,
    path: str = "/",
    max_age: int | None = None,
    http_only: bool = True,
    secure: bool = True,
    same_site: str | None = "Lax",
    domain: str | None = None,
    expires: str | None = None,
    django: bool = False,
) -> tuple[str, str]: ...
def decode_path_params(params: dict[str, str]) -> dict[str, str]: ...
def parse_bool(raw: str) -> bool: ...
def parse_int(raw: str) -> int: ...
def parse_float(raw: str) -> float: ...
def parse_uuid(raw: str) -> UUID: ...
def extract_boundary(content_type: str) -> str: ...
def same_site_origin(
    origin: str | None, fetch_site: str, host: str, scheme: str
) -> bool: ...
def websocket_close_reason(code: int, reason: str) -> str: ...
def websocket_origin_allowed(
    origin: str | None,
    host: str | None,
    https: bool,
    route_origins: list[str],
    cors_origins: list[str],
) -> bool: ...
def parse_page_params(
    query: dict[str, list[str]], default_size: int, upper: int
) -> tuple[int, int, list[tuple[str, str, str]]]: ...
def parse_cursor_params(
    query: dict[str, list[str]], default_size: int, upper: int
) -> tuple[int, str | None, list[tuple[str, str, str]]]: ...
def snake_case(name: str) -> str: ...
def app_label(module: str) -> str: ...
def resolve_model_names(
    class_name: str,
    table: str,
    label: str,
    plural: str,
    abstract_model: bool,
    module: str = "",
    app: str = "",
) -> tuple[str, str, str, bool, str]: ...
