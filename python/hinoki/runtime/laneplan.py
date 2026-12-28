"""Which lane each route takes on the Rust server, and why, for ``hinoki routes``.

``decide_lanes`` observes; it changes no choice. It asks the same functions the
server asks (``select_crud_plan``, ``lane_refusal``'s gates, the in-task rule), so
the report cannot drift from them. The server keeps calling those functions
itself. Nothing here opens a database or runs application code: it reads handler
source and the settings an application already holds.

======================  ====================================================
mode                    meaning
======================  ====================================================
``crud``                a generated CRUD plan: Rust runs the SQL
``driven``              the handler coroutine is driven without an asyncio task
``driven_in_task``      on the lane, but a guard hook starts each request in one
``rust_inputs``         Rust matches the route and binds its inputs, the
                        handler runs in an asyncio task
``static``              an ``http.Static`` mount: on the native lane Rust
                        answers it whole; on the Python lane Python runs the
                        route and Rust looks the file up
``pipeline``            the full Python request pipeline
======================  ====================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from hinoki.resources import GENERATED
from hinoki.routing import STATIC_ATTR
from hinoki.runtime.crudplan import select_crud_plan
from hinoki.runtime.nativelane import Blocker, lane_blockers, task_refusal
from hinoki.runtime.servercore import native_handler_eligible, static_blockers

if TYPE_CHECKING:
    from hinoki.runtime.binding import Binding
    from hinoki.runtime.pipeline import Pipeline

Mode = Literal["crud", "driven", "driven_in_task", "rust_inputs", "pipeline", "static"]


@dataclass(frozen=True, slots=True)
class LaneDecision:
    """The lane of one route. ``reason`` is the first blocker's code
    (``native_dispatch`` for a handler the lane drives), ``blockers`` is empty when
    the route is native and unconditional, and ``crud_reason`` is what
    ``select_crud_plan`` said."""

    lane: Literal["native", "python"]
    mode: Mode
    reason: str
    blockers: tuple[Blocker, ...]
    crud_reason: str


def decide_lane(
    binding: Binding, pipeline: Pipeline, native_dispatch: bool = True
) -> LaneDecision:
    """The lane of one binding, as Kiso selects it at worker startup."""
    if getattr(binding.route.handler, STATIC_ATTR, False):
        return static_lane(binding, pipeline)
    return routed_lane(binding, pipeline, native_dispatch)


def static_lane(binding: Binding, pipeline: Pipeline) -> LaneDecision:
    """An ``http.Static`` mount: Rust answers a public one whole; with a gate
    closed, Python runs the route and Rust still looks the file up."""
    found = tuple(
        Blocker(code, detail, None)
        for code, detail in static_blockers(binding, pipeline)
    )
    if not found:
        return LaneDecision("native", "static", "native_static", (), "")
    return LaneDecision("python", "static", found[0].code, found, "")


def routed_lane(
    binding: Binding, pipeline: Pipeline, native_dispatch: bool
) -> LaneDecision:
    """The lane of an ordinary route."""
    try:
        selection, crud_reason = select_crud_plan(binding, pipeline)
    except Exception:
        selection, crud_reason = None, "native_plan_build_failed"
    if selection is not None:
        return LaneDecision("native", "crud", crud_reason, (), crud_reason)
    found = lane_blockers(binding, pipeline.events, tracing=pipeline.has_tracing())
    if not found and native_dispatch:
        hook = task_refusal(binding, pipeline.events)
        if hook is None:
            return LaneDecision("native", "driven", "native_dispatch", (), crud_reason)
        task = (Blocker("guard_needs_task", hook, None),)
        return LaneDecision(
            "native", "driven_in_task", "native_dispatch", task, crud_reason
        )
    leading = []
    if not native_dispatch:
        leading.append(Blocker("native_dispatch_off", "", None))
    generated = getattr(binding.route.handler, GENERATED, False)
    if generated or crud_reason == "native_plan_build_failed":
        leading.append(Blocker(crud_reason, "", None))
    blockers = tuple(leading)
    blockers += tuple(b for b in found if b.code not in {x.code for x in leading})
    mode: Mode = "rust_inputs" if native_handler_eligible(binding) else "pipeline"
    return LaneDecision("python", mode, blockers[0].code, blockers, crud_reason)


def decide_lanes(
    pipeline: Pipeline, *, native_dispatch: bool = True
) -> list[LaneDecision]:
    """One decision per binding, in the pipeline's action order. With
    ``native_dispatch`` off the lane drives nothing, as in ``serve``."""
    return [
        decide_lane(binding, pipeline, native_dispatch) for binding in pipeline.bindings
    ]


# code -> (what it means, what to change; ``None`` when the route stays on Python
# by design or while the feature that causes it is used).
LANE_HINTS: dict[str, tuple[str, str | None]] = {
    "native_dispatch_off": (
        "`server.native_dispatch` is false, so no handler is driven by the lane",
        "set it to true, or leave it unset",
    ),
    "tracing_enabled": (
        "`TracingModule` is registered, so requests run on the Python pipeline to "
        "record server spans and propagate W3C trace context",
        None,
    ),
    "static_access": (
        "`access=` on a static mount: Python checks the caller, then Rust looks "
        "the file up and the server sends it",
        None,
    ),
    "rate_limit": (
        "the rate limit runs in the Python pipeline",
        None,
    ),
    "streamed_response": (
        "a streamed answer is written by the Python pipeline",
        None,
    ),
    "sync_handler": (
        "a plain `def` handler runs on the executor",
        "make it `async def` and await only ORM calls on a `Model`",
    ),
    "constrained_query_parameter": (
        "a query parameter has `Field(...)` constraints, which only Python checks",
        "drop `Field(...)` and check the bound in the handler, or keep the Python lane",
    ),
    "lax_query_parameter": (
        "`query_coerce=Coerce.LAX` reads a query parameter, which only Python does",
        "keep the Python lane, or send the canonical spelling and drop the option",
    ),
    "on_not_acceptable": (
        "`on_not_acceptable=` answers a redirect, which the Python pipeline builds",
        "keep the Python lane, or drop the option and accept the 406",
    ),
    "deprecated": (
        "the Python pipeline adds the `Deprecation` header",
        None,
    ),
    "idempotent": (
        "`idempotent=` claims and replays the key in the Python pipeline",
        None,
    ),
    "middleware": (
        "per-route middleware runs in the Python pipeline",
        "if it only guards or limits, use `access` or `rate_limit`; otherwise keep it",
    ),
    "cookie_origin_check": (
        "an unsafe method with cookie authentication needs the pipeline's origin check",
        None,
    ),
    "class_constructor": (
        "the class API defines `__init__` or `__new__`, which is application code",
        "build state in the handler or in a dependency",
    ),
    "class_response_headers": (
        "the class API sets `response_headers`",
        "set the headers on the response in the handler",
    ),
    "body_shape": (
        "the route has no single `Schema` body, or mixes a body with `Query[Schema]`",
        "declare exactly one `Schema` body parameter and no `Query[Schema]`",
    ),
    "custom_parser": (
        "the route uses a parser that is not a built-in one",
        "use the built-in parsers",
    ),
    "custom_renderer": (
        "the route uses a renderer that is not a built-in one",
        "use the built-in renderers",
    ),
    "unsupported_input": (
        "Rust binds only `str`, `int`, `float`, `bool`, `UUID` path and query values",
        "read the other inputs through a supported parameter, or keep the Python lane",
    ),
    "path_params_mismatch": (
        "not every path name is a handler parameter",
        "bind each `{name}` of the path as a parameter",
    ),
    "needs_session": ("the handler reads the session", "drop the session parameter"),
    "takes_request": (
        "the handler takes the `Request`",
        "read what you need through typed parameters and drop `Request`",
    ),
    "auth_rejected_handler": (
        "an `AuthRejected` event handler needs an asyncio task",
        "remove the handler, or keep the Python lane",
    ),
    "rate_limited_handler": (
        "a `RateLimited` event handler needs an asyncio task",
        "remove the handler, or keep the Python lane",
    ),
    "proof_failed": ("the handler could not be proven native", None),
    "proof_not_plain_async": (
        "the handler is not a plain `async def` function",
        "use a plain `async def` function",
    ),
    "proof_wrapped": (
        "another decorator wraps the handler",
        "remove the wrapping decorator",
    ),
    "proof_no_source": (
        "the handler's source is not available to read",
        "run from files, not a REPL or an archive without source",
    ),
    "proof_await_not_model": (
        "the handler awaits something that is not an ORM call on a `Model` class",
        "move the call out of the handler, or keep the Python lane",
    ),
    "proof_queryset_step": (
        "the handler uses a query step the lane does not run",
        "use a listed step; `for_update` runs on the Python lane only",
    ),
    "proof_model_override": (
        "a model method of the write path is overridden",
        None,
    ),
    "proof_write_hooks": ("the model has write hooks", None),
    "proof_model_events": ("the model has event handlers for this write", None),
    "proof_local_name": (
        "the awaited call starts from a local variable",
        "call it on the model class directly",
    ),
    "proof_async_construct": (
        "`async with`, `async for`, `yield` or an async comprehension needs a task",
        None,
    ),
    "proof_asyncio": ("the handler uses `asyncio` or `anyio` directly", None),
    "proof_helper": (
        "a helper the handler awaits is not a plain module-level async function",
        "inline the helper, or keep it module-level, closure-free and not recursive",
    ),
    "guard_needs_task": (
        "a guard hook awaits something that is not provably native, so each request "
        "starts in an asyncio task",
        "make the hook await only ORM reads, or accept the task",
    ),
    "crud_validation_errors": (
        "`crud(errors=...)` maps this write's validation answer, which Rust renders "
        "from a fixed template",
        None,
    ),
    "model_rule_handler": (
        "an `app.error_handler` for a Model rule may answer an unknown or excess "
        "linked id, which Rust renders from a fixed template",
        None,
    ),
    "input_errors": (
        "`input_errors=` answers invalid input with its own class, which only "
        "Python builds",
        None,
    ),
    "forbidden_query": (
        "`forbidden_query=` refuses query keys, which only the Python binding checks",
        None,
    ),
    "field_selection": (
        "`fields=` projects the answer to the names the client asked for, which "
        "only the Python pipeline does",
        None,
    ),
    "deferred_body": (
        "a `Deferred[...]` body is checked when the action asks for it, which "
        "only the Python binding can do",
        None,
    ),
    "typed_answers": (
        "the action returns an `http.Answer`, which the Python pipeline checks and "
        "renders",
        None,
    ),
    "error_formatter": (
        "the application's error formatter covers statuses this lane answers, "
        "and only Python runs it",
        "narrow it with `errors.scoped(formatter, statuses)`, remove "
        "`error_formatter`, or keep the Python lane",
    ),
    "response_options": (
        "JSON response settings change the answer, which Rust writes in the default "
        "form only",
        "leave the JSON response settings at their defaults",
    ),
    "unordered": (
        "the resource has no stable order, so Rust cannot page it",
        "declare an ordering with a unique tie-breaker",
    ),
    "python_on_delete": (
        "deleting the model touches related rows that Python handles",
        None,
    ),
    "user_resolver": ("`Access.user` is application code", None),
    "post_binding_user": (
        "`Access(user_timing='after_binding')` resolves the user after Python binding",
        None,
    ),
    "custom_route_or_access_policy": (
        "the route or its `Access` policy differs from the generated one",
        "use the generated route and a plain `Access` policy",
    ),
    "custom_or_unsupported_model": (
        "the model has a customised write path or an unsupported field",
        None,
    ),
    "model_event_handlers": ("a model event handler listens to this action", None),
    "auth_event_handlers": ("an `AuthRejected` event handler is registered", None),
    "custom_owner_type": ("the CRUD class is not a plain `CrudBase` subclass", None),
    "legacy_or_custom_resource": ("the resource is not a `crud(...)` one", None),
    "generated_route_shape_changed": (
        "the generated route was changed after generation",
        "keep the generated route as generated",
    ),
    "lax_schema": ("a schema uses lax coercion, which Python runs", None),
    "custom_or_unsupported_schema": (
        "a schema has validation or defaults Rust cannot apply",
        None,
    ),
    "database_module_missing_or_custom": (
        "the application has no stock database module",
        None,
    ),
    "database_dialect_unsupported": (
        "the database URL is not PostgreSQL, SQLite or MySQL",
        None,
    ),
    "decimal_order_unsupported_on_sqlite": (
        "SQLite stores a `Decimal` as text, so Rust cannot order by it",
        None,
    ),
    "database_methods_or_not_found_handler_customized": (
        "the database module or its not-found handler is customised",
        None,
    ),
    "native_plan_build_failed": ("the native plan could not be built", None),
}


def explain(blocker: Blocker) -> tuple[str, str | None]:
    """Plain words for a blocker: what keeps the route off the lane and what to
    change, ``None`` when nothing does."""
    return LANE_HINTS.get(blocker.code, (blocker.code.replace("_", " "), None))
