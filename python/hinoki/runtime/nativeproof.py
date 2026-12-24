"""A static proof that an async handler awaits only native database calls.

The native lane runs a handler outside an asyncio task, so a handler that
needs one (``asyncio.timeout``, ``TaskGroup``, ``current_task``) would fail
half way, after queries already ran. The lane therefore takes only handlers
this module proves safe, and anything it cannot prove stays on the Python
path. A proof looks at the handler's own source, which must be a plain
function, and accepts exactly these awaits, with names resolved to the real
objects when the application starts::

    await Model.aget(...)             # also aget_or_none
    await Model.filter(...).afirst()  # also aget, acount, aexists
    await Model.filter(...).order_by(...).limit(...)   # the rows
    await Model.filter(...).select_related(...).aget()  # joined in one query

``Model`` must be a ``hinoki.Model`` and every link of the chain a stock
method. Any other await, ``async with``, ``async for``, async comprehension,
nested ``async def`` or ``yield`` means no proof, and so does a direct use of
``asyncio`` or ``anyio`` in the handler body (``current_task`` returns nothing
outside a task). The proof assumes the ORM and the model classes are not
replaced after startup, and it does not look into functions the handler calls:
their own use of the current task is outside its reach.

The guards of a route (its authentication provider and rate limit policy) are
judged by the same rules, hook by hook (``own_code_refusal``): a guard with an
unprovable ``async def`` hook of the application does not keep the route off
the lane, but makes it start in an asyncio task.
"""

import ast
import contextlib
import contextvars
import inspect
import textwrap
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, cast

from hinoki.events import Created, Deleted, EventBus, Updated
from hinoki.orm.model import Model

MODEL_STARTS = frozenset({"filter", "exclude", "all"})
MODEL_TERMINALS = frozenset({"aget", "aget_or_none", "aget_as", "aget_or_none_as"})
MODEL_WRITES = frozenset(
    {
        "acreate",
        "aupdate",
        "aupdate_where",
        "adelete",
        "abulk_create",
        "abulk_update",
        "abulk_delete",
    }
)
QUERYSET_BUILDERS = frozenset(
    {
        "filter",
        "exclude",
        "select_related",
        "prefetch_related",
        "order_by",
        "limit",
        "offset",
    }
)
QUERYSET_TERMINALS = frozenset(
    {
        "aget",
        "afirst",
        "acount",
        "aexists",
        "aproject",
        "apaginate_as",
        "aget_as",
        "aget_or_none_as",
    }
)
QUERYSET_WRITES = frozenset({"aupdate", "adelete"})
# The model event a write emits; ``aupdate`` and ``aupdate_where`` emit none.
MODEL_WRITE_EVENTS: dict[str, type] = {
    "acreate": Created,
    "abulk_create": Created,
    "abulk_update": Updated,
    "adelete": Deleted,
    "abulk_delete": Deleted,
}
QUERYSET_WRITE_EVENTS: dict[str, type] = {"adelete": Deleted}
# What a write calls on the model: none of it may be replaced.
WRITE_PATH = (
    "insert",
    "insert_observed",
    "write_insert",
    "write_update",
    "save_with",
    "save_observed",
    "event_transaction",
    "asave",
    "from_schema",
    "merged_values",
    "load_stored",
    "validate_values",
    "hook_transaction",
    "run_hooks",
    "bulk_instances",
    "insert_all",
    "saved_rows",
    "save_all",
)
TASK_MODULES = frozenset({"asyncio", "_asyncio", "anyio"})
TASK_APIS = frozenset({"asyncio", "anyio", "current_task", "all_tasks"})
MAX_HELPER_DEPTH = 8
MISSING = object()
UNSUPPORTED = (
    ast.AsyncWith,
    ast.AsyncFor,
    ast.AsyncFunctionDef,
    ast.Yield,
    ast.YieldFrom,
)


class ProofError(Exception):
    """The reason a handler is not provably native. ``code`` is a stable name
    for it (``proof_*``); the message is prose and may name the offender."""

    def __init__(self, message: str, code: str = "proof_failed") -> None:
        super().__init__(message)
        self.code = code


class Finding(NamedTuple):
    """One reason a handler is not provable, where it was found (``path:line``,
    relative to the working directory when inside it) when the source says."""

    code: str
    message: str
    location: str | None


class Findings:
    """The bounded, de-duplicated findings of one proof walk."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.items: list[Finding] = []

    def add(
        self, func: types.FunctionType, node: ast.AST | None, error: ProofError
    ) -> None:
        finding = Finding(error.code, str(error), source_location(func, node))
        if not any(found[::2] == finding[::2] for found in self.items):
            self.items.append(finding)
        if len(self.items) >= self.limit:
            raise FindingsFull


class FindingsFull(Exception):
    """The walk found as many reasons as were asked for."""


def source_location(func: types.FunctionType, node: ast.AST | None) -> str | None:
    """``path:line`` of ``node`` inside ``func``'s source, if that is known."""
    line = getattr(node, "lineno", None)
    try:
        path = inspect.getsourcefile(func)
    except TypeError:
        return None
    if line is None or path is None:
        return None
    with contextlib.suppress(ValueError, FileNotFoundError):  # outside or no cwd
        path = str(Path(path).relative_to(Path.cwd()))
    return f"{path}:{func.__code__.co_firstlineno + line - 1}"


def function_tree(func: Callable[..., Any]) -> tuple[types.FunctionType, ast.AST]:
    """The handler and the syntax tree of its own source."""
    if not isinstance(func, types.FunctionType) or not inspect.iscoroutinefunction(
        func
    ):
        raise ProofError("not a plain async function", "proof_not_plain_async")
    if inspect.unwrap(func) is not func:
        raise ProofError("wrapped by another decorator", "proof_wrapped")
    try:
        source = textwrap.dedent(inspect.getsource(func))
        tree = ast.parse(source)
    except (OSError, TypeError, SyntaxError):
        raise ProofError("its source is not available", "proof_no_source") from None
    definition = tree.body[0] if tree.body else None
    if not isinstance(definition, ast.AsyncFunctionDef):
        raise ProofError("its source is not one async function", "proof_no_source")
    return func, definition


def resolve(func: types.FunctionType, node: ast.expr) -> object:
    """The object a dotted name stands for, from the closure or the module."""
    if isinstance(node, ast.Attribute):
        owner = resolve(func, node.value)
        if not isinstance(owner, types.ModuleType):
            raise ProofError(
                f"{node.attr} is read from something that is not a module",
                "proof_await_not_model",
            )
        try:
            return getattr(owner, node.attr)
        except AttributeError:
            raise ProofError(
                f"{node.attr} is not defined yet", "proof_await_not_model"
            ) from None
    if not isinstance(node, ast.Name):
        raise ProofError(
            "an await starts from something other than a name", "proof_await_not_model"
        )
    code = func.__code__
    if node.id in code.co_varnames or node.id in code.co_cellvars:
        raise ProofError(f"{node.id} is a local name", "proof_local_name")
    if node.id in code.co_freevars:
        cells = dict(zip(code.co_freevars, func.__closure__ or (), strict=False))
        try:
            return cells[node.id].cell_contents
        except (KeyError, ValueError):
            raise ProofError(
                f"{node.id} is not bound yet", "proof_await_not_model"
            ) from None
    found = func.__globals__.get(node.id, MISSING)
    if found is MISSING:
        raise ProofError(
            f"{node.id} is not a module-level name", "proof_await_not_model"
        )
    return found


def chain_of(operand: ast.expr) -> tuple[ast.expr, list[str]]:
    """The root expression and the method names of ``root.a(...).b(...)``."""
    links: list[str] = []
    current = operand
    while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
        links.insert(0, current.func.attr)
        current = current.func.value
    return current, links


def is_stock(model: type[Model], name: str) -> bool:
    stock = getattr(Model, name, None)
    own = getattr(model, name, None)
    return getattr(own, "__func__", own) is getattr(stock, "__func__", stock)


def check_write(model: type[Model], bus: EventBus | None, kind: type | None) -> None:
    """A write is native only for a model whose write path is stock and that
    has no hook: a hook is application code that may await anything. A handler
    for the event the write emits (``kind``) is application code too."""
    for name in WRITE_PATH:
        if not is_stock(model, name):
            raise ProofError(
                f"{model.__name__}.{name} is overridden", "proof_model_override"
            )
    if model.write_hooks():
        raise ProofError(f"{model.__name__} has write hooks", "proof_write_hooks")
    if bus is not None and kind is not None and bus.registered(kind, model):
        raise ProofError(
            f"{model.__name__} has {kind.__name__} event handlers", "proof_model_events"
        )


def check_chain(model: type[Model], links: list[str], bus: EventBus | None) -> None:
    first, rest = links[0], links[1:]
    if not is_stock(model, first):
        raise ProofError(
            f"{model.__name__}.{first} is overridden", "proof_model_override"
        )
    if first in MODEL_TERMINALS | MODEL_WRITES:
        if rest:
            raise ProofError(
                f"{first} is followed by more calls", "proof_queryset_step"
            )
        if first in MODEL_WRITES:
            check_write(model, bus, MODEL_WRITE_EVENTS.get(first))
        return
    if first not in MODEL_STARTS:
        raise ProofError(
            f"{model.__name__}.{first} is not a native query", "proof_queryset_step"
        )
    check_steps(model, rest, bus)


def check_steps(model: type[Model], steps: list[str], bus: EventBus | None) -> None:
    for name in steps[:-1]:
        if name not in QUERYSET_BUILDERS:
            raise ProofError(
                f"{name} is not a native query step", "proof_queryset_step"
            )
    if not steps:
        return
    last = steps[-1]
    if last not in QUERYSET_BUILDERS | QUERYSET_TERMINALS | QUERYSET_WRITES:
        raise ProofError(f"{last} is not a native query step", "proof_queryset_step")
    if last in QUERYSET_WRITES:
        check_write(model, bus, QUERYSET_WRITE_EVENTS.get(last))


def resolve_helper(
    func: types.FunctionType, node: ast.expr
) -> types.FunctionType | None:
    """Resolve a direct call ``helper(...)`` to a module-local plain async
    function, or ``None`` when ``node`` is not a call to a defined function."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
        return None
    name = node.func.id
    code = func.__code__
    if name in code.co_varnames or name in code.co_cellvars or name in code.co_freevars:
        return None
    found = func.__globals__.get(name, MISSING)
    if found is MISSING or not isinstance(found, types.FunctionType):
        return None
    if found.__globals__ is not func.__globals__:
        raise ProofError(f"{name} is not defined in this module", "proof_helper")
    if found.__code__.co_freevars:
        raise ProofError(f"{name} captures closure variables", "proof_helper")
    return found


def check_helper(
    helper: types.FunctionType,
    bus: EventBus | None,
    depth: int,
    seen: frozenset[types.FunctionType],
    proved: set[types.FunctionType],
    sink: Findings | None,
) -> None:
    """Prove a module-local async helper under the same rules, with bounded
    depth and cycle detection."""
    if helper in seen:
        raise ProofError(f"{helper.__name__} is recursive", "proof_helper")
    if depth >= MAX_HELPER_DEPTH:
        raise ProofError("helper call depth exceeded", "proof_helper")
    if helper not in proved:
        _prove(helper, bus, depth + 1, seen, proved, sink)
        proved.add(helper)


def check_await(
    func: types.FunctionType,
    node: ast.Await,
    bus: EventBus | None,
    depth: int,
    seen: frozenset[types.FunctionType],
    proved: set[types.FunctionType],
    sink: Findings | None,
) -> None:
    root, links = chain_of(node.value)
    if not links:
        helper = resolve_helper(func, node.value)
        if helper is None:
            raise ProofError(
                "an await is not a call on a model", "proof_await_not_model"
            )
        check_helper(helper, bus, depth, seen, proved, sink)
        return
    target = resolve(func, root)
    if not (isinstance(target, type) and issubclass(target, Model)):
        raise ProofError("an await is not on a Model class", "proof_await_not_model")
    check_chain(target, links, bus)


def uses_task_api(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in TASK_APIS
    return isinstance(node, ast.Attribute) and node.attr in TASK_APIS


def names_task_api(func: types.FunctionType, node: ast.AST) -> bool:
    """A name bound to asyncio or anyio, whatever it is called here
    (``from asyncio import current_task as owner``)."""
    if not isinstance(node, ast.Name):
        return False
    try:
        found = resolve(func, node)
    except ProofError:
        return False
    owner = found.__name__ if isinstance(found, types.ModuleType) else None
    owner = owner or getattr(found, "__module__", None) or ""
    return owner.split(".")[0] in TASK_MODULES


def imports_task_api(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] in TASK_MODULES
    if isinstance(node, ast.Import):
        return any(a.name.split(".")[0] in TASK_MODULES for a in node.names)
    return False


def comprehension_is_async(node: ast.AST) -> bool:
    return isinstance(node, ast.comprehension) and bool(node.is_async)


def check_node(
    func: types.FunctionType,
    node: ast.AST,
    bus: EventBus | None,
    depth: int,
    seen: frozenset[types.FunctionType],
    proved: set[types.FunctionType],
    sink: Findings | None,
) -> None:
    """Raise :class:`ProofError` if this one syntax node is not provable."""
    if isinstance(node, UNSUPPORTED) or comprehension_is_async(node):
        raise ProofError(f"it uses {type(node).__name__}", "proof_async_construct")
    if uses_task_api(node) or imports_task_api(node) or names_task_api(func, node):
        raise ProofError("it uses asyncio directly", "proof_asyncio")
    if isinstance(node, ast.Await):
        check_await(func, node, bus, depth, seen, proved, sink)


def _prove(
    func: Callable[..., Any],
    bus: EventBus | None,
    depth: int,
    seen: frozenset[types.FunctionType],
    proved: set[types.FunctionType],
    sink: Findings | None = None,
) -> None:
    """Walk ``func``: with no ``sink`` the first reason is raised, with one every
    reason (up to its limit) is recorded and the walk goes on."""
    try:
        function, definition = function_tree(func)
    except ProofError as error:
        if sink is None or not isinstance(func, types.FunctionType):
            raise
        sink.add(func, None, error)
        return
    active = seen | {function}
    for node in ast.walk(definition):
        if node is definition:
            continue
        try:
            check_node(function, node, bus, depth, active, proved, sink)
        except ProofError as error:
            if sink is None:
                raise
            sink.add(function, node, error)


def prove(func: Callable[..., Any], bus: EventBus | None = None) -> None:
    """Raise :class:`ProofError` with the reason unless ``func`` is provably
    native. With the application's ``bus``, a write whose model event has a
    handler is not."""
    _prove(func, bus, 0, frozenset(), set())


def proof_findings(
    func: Callable[..., Any], bus: EventBus | None = None, limit: int = 5
) -> list[Finding]:
    """Every reason ``func`` is not provably native, up to ``limit``, in the
    order the proof meets them: the first is what :func:`prove` raises."""
    sink = Findings(limit)
    try:
        _prove(func, bus, 0, frozenset(), set(), sink)
    except FindingsFull:
        pass
    except ProofError as error:  # a callable that is not a plain function
        sink.items.append(Finding(error.code, str(error), None))
    return sink.items


def native_refusal(func: Callable[..., Any], bus: EventBus | None = None) -> str | None:
    """Why ``func`` stays on the Python path, or ``None`` when it is provable."""
    try:
        prove(func, bus)
    except ProofError as reason:
        return str(reason)
    return None


# The methods Hinoki calls on a guard: the pipeline on a provider
# (``authenticate``) and on a rate limit policy (``check``, ``acheck``,
# ``adecide``), and Hinoki's provider classes on themselves.
GUARD_HOOKS = (
    "authenticate",
    "resolve",
    "resolve_token",
    "resolve_claims",
    "keys_for",
    "check",
    "acheck",
    "adecide",
    "_read_request",
    "_authenticate_cookie",
    "_resolved_claims",
    "_find_keys",
)
# The hooks Hinoki awaits whatever they are: a plain ``def`` one returns an
# awaitable that runs without the executor's move to a task. ``JWTAuth`` also
# awaits ``resolve_token`` directly for a token read from a cookie.
AWAITED_HOOKS = frozenset(
    {"acheck", "adecide", "_read_request", "_authenticate_cookie"}
    | {"_resolved_claims", "_find_keys"}
)


def is_async(func: object) -> bool:
    return inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func)


def is_awaited(target: object, name: str) -> bool:
    if name == "resolve_token":
        return inspect.getattr_static(target, "cookie", None) is not None
    return name in AWAITED_HOOKS


def is_hinoki_module(name: object) -> bool:
    return isinstance(name, str) and name.split(".")[0] == "hinoki"


def hook_of(target: object, name: str) -> tuple[object, type | None]:
    """What ``target.name`` is and the class that defines it, without running
    a descriptor; the class is ``None`` for a value the instance holds (in its
    ``__dict__`` or a slot)."""
    held = getattr(target, "__dict__", {})
    if name in held:
        return held[name], None
    for klass in type(target).__mro__:
        if name in klass.__dict__:
            value = klass.__dict__[name]
            if isinstance(value, types.MemberDescriptorType):
                return getattr(target, name, MISSING), None
            return value, klass
    return MISSING, None


def is_hinoki_own(func: object, klass: type | None) -> bool:
    """A method a Hinoki class defines with Hinoki's code. The function's
    globals tell where it was written: a wrapper copies the ``__module__`` of
    what it wraps, not its globals."""
    return (
        klass is not None
        and is_hinoki_module(klass.__module__)
        and isinstance(func, types.FunctionType)
        and not hasattr(func, "__wrapped__")
        and is_hinoki_module(func.__globals__.get("__name__"))
    )


def hook_refusal(
    target: object, name: str, bus: EventBus | None, judged: set[int]
) -> str | None:
    """Why the hook ``name`` of a guard may need an asyncio task: an ``async
    def``, or any callable Hinoki awaits directly, that is not Hinoki's own
    and that the proof refuses."""
    value, klass = hook_of(target, name)
    func = getattr(value, "__func__", value)
    judge = is_async(func) or (callable(func) and is_awaited(target, name))
    if not judge or id(func) in judged or is_hinoki_own(func, klass):
        return None
    judged.add(id(func))
    reason = native_refusal(cast("Callable[..., Any]", func), bus)
    if reason is not None and klass is None:
        reason = f"{name} is set on the instance: {reason}"
    elif reason is not None:
        reason = f"{type(target).__name__}.{name}: {reason}"
    return reason


def own_code_refusal(target: object, bus: EventBus | None = None) -> str | None:
    """Why the application code of a guard (an authentication provider or a
    rate limit policy) may need an asyncio task, or ``None`` when every hook
    Hinoki calls on it (``GUARD_HOOKS``, read through the instance) is
    Hinoki's own, synchronous or provable. Other methods are reached only from
    a hook, whose ``await self.helper()`` the proof already refuses. A plain
    ``def`` hook runs on the executor, and that wait already moves the request
    to a task, except where Hinoki awaits it directly (``is_awaited``)."""
    judged: set[int] = set()
    for name in GUARD_HOOKS:
        reason = hook_refusal(target, name, bus, judged)
        if reason is not None:
            return reason
    return None


def _attribute_is_context_free(func: types.FunctionType, node: ast.Attribute) -> bool:
    try:
        owner = resolve(func, node.value)
    except ProofError:
        return False
    return (
        isinstance(owner, types.ModuleType)
        and "__getattr__" not in owner.__dict__
        and not isinstance(owner.__dict__.get(node.attr), contextvars.ContextVar)
    )


def _expr_is_context_free(func: types.FunctionType, node: ast.expr) -> bool:
    if isinstance(node, ast.Constant | ast.Name):
        return True
    if isinstance(node, ast.Attribute):
        return _attribute_is_context_free(func, node)
    items: list[ast.expr | None] = []
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        items = list(node.elts)
    elif isinstance(node, ast.Dict):
        items = [*node.keys, *node.values]
    else:
        return False
    # A ``None`` key is a ``**`` unpacking, which runs user code.
    return all(item is not None and _expr_is_context_free(func, item) for item in items)


def _stmt_is_context_free(func: types.FunctionType, stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr):
        return isinstance(stmt.value, ast.Constant)
    if isinstance(stmt, ast.Return):
        return stmt.value is None or _expr_is_context_free(func, stmt.value)
    return False


def has_await(func: Callable[..., Any]) -> bool:
    """Whether ``func``'s own body contains an ``await`` expression."""
    try:
        _, definition = function_tree(func)
    except ProofError:
        return False
    return any(isinstance(node, ast.Await) for node in ast.walk(definition))


def is_context_free(func: Callable[..., Any]) -> bool:
    """Whether ``func`` is statically proven to never call any callable,
    invoke user operators/subscripts/iteration, await anything, or read/write
    any ``ContextVar``. Only literal/container returns, name loads and safe
    module-attribute lookups without ``__getattr__`` are accepted."""
    try:
        function, definition = function_tree(func)
    except ProofError:
        return False
    if not isinstance(definition, ast.AsyncFunctionDef):
        return False
    return all(_stmt_is_context_free(function, stmt) for stmt in definition.body)
