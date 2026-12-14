"""Send each case to both servers and settle the outcome.

Python orchestrates; the network I/O is the Rust HTTP client with
one attempt, no redirects, bounded timeouts and an 8 MiB response cap, so a
divergence is never retried away or followed. Nothing in a catalogue is
executed; the only dynamic text is the environment values behind ``env``
references, which are masked in every output.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from urllib.parse import unquote, urlsplit

from hinoki.blocking import refuse_event_loop
from hinoki.http.clients import HTTPClient, Retry, Timeouts
from hinoki.parity import dbrows, recorder
from hinoki.parity.catalogue import (
    Case,
    Catalogue,
    CatalogueError,
    DbCheck,
    Divergence,
    Request,
    build_request,
    resolve_value,
)
from hinoki.parity.compare import (
    BodyRules,
    Difference,
    Reply,
    compare_json,
    compare_replies,
)
from hinoki.parity.redact import Redactor
from hinoki.parity.report import Report, Result, display_target

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_CONCURRENCY = 16
DEFAULT_DEADLINE = 30 * 60.0
CONNECT_CAP = 5.0
SKIP_MUTATION = "needs --allow-mutations"
SKIP_DB = "needs --ref-db and --cand-db"


@dataclass(slots=True)
class _Side:
    """What one server (and its database and recorder) produced for a case."""

    reply: Reply | None = None
    rows: list[dict[str, Any]] | None = None
    calls: list[recorder.Call] | None = None
    error: str = ""


def _settle(
    divergence: Divergence | None, found: list[Difference]
) -> tuple[str, Divergence | None]:
    if not found:
        return ("fixed" if divergence else "equal"), divergence
    if divergence is None:
        return "diverged", None
    covered = all(divergence.covers(d.aspect) for d in found)
    return ("expected" if covered else "diverged"), divergence


def _check_base(url: str, label: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise CatalogueError(f"{label} must be an http or https URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise CatalogueError(f"{label} must not carry userinfo, a query or a fragment")
    return url.rstrip("/")


class Runner:
    """Runs a catalogue against a reference and a candidate server.

    Raises ``CatalogueError`` from the constructor, before anything is sent,
    for every usage problem (limits, missing environment variables, URLs).
    """

    def __init__(  # noqa: PLR0913 - one named option per command-line option
        self,
        *,
        ref: str,
        cand: str,
        catalogue: Catalogue,
        allow_mutations: bool = False,
        environ: Mapping[str, str] | None = None,
        ref_db: str | None = None,
        cand_db: str | None = None,
        ref_recorder: str | None = None,
        cand_recorder: str | None = None,
        concurrency: int = 1,
        deadline: float = DEFAULT_DEADLINE,
        redact_headers: Sequence[str] = (),
        redact_queries: Sequence[str] = (),
    ) -> None:
        self.ref = _check_base(ref, "--ref")
        self.cand = _check_base(cand, "--cand")
        if self.ref == self.cand:
            raise CatalogueError("--ref and --cand name the same server")
        self.catalogue = catalogue
        self.allow_mutations = allow_mutations
        self.concurrency = concurrency
        self.deadline = deadline
        self.databases = self._databases(ref_db, cand_db)
        self.recorders = self._recorders(ref_recorder, cand_recorder)
        self._check_limits()
        self._secrets = catalogue.secrets(os.environ if environ is None else environ)
        self.redactor = self._redactor(redact_headers, redact_queries)
        self._clients: tuple[HTTPClient, HTTPClient] | None = None
        self._done: dict[str, Result] = {}
        self._stopped = ""
        self._interrupted = False

    def __repr__(self) -> str:
        return f"Runner({len(self.catalogue.cases)} cases)"

    @staticmethod
    def _databases(ref: str | None, cand: str | None) -> tuple[str, str] | None:
        if ref is None and cand is None:
            return None
        if ref is None or cand is None:
            raise CatalogueError("pass both --ref-db and --cand-db, or neither")
        try:
            same = dbrows.family(ref) == dbrows.family(cand)
        except dbrows.DbError as error:
            raise CatalogueError(str(error)) from error
        if not same:
            raise CatalogueError(
                "--ref-db and --cand-db must use the same database family"
            )
        return ref, cand

    @staticmethod
    def _recorders(ref: str | None, cand: str | None) -> tuple[str, str] | None:
        if ref is None and cand is None:
            return None
        if ref is None or cand is None:
            raise CatalogueError(
                "pass both --ref-recorder and --cand-recorder, or neither"
            )
        return _check_base(ref, "--ref-recorder"), _check_base(cand, "--cand-recorder")

    def _check_limits(self) -> None:
        if not 1 <= self.concurrency <= MAX_CONCURRENCY:
            raise CatalogueError(f"--concurrency must be 1-{MAX_CONCURRENCY}")
        if self.deadline <= 0:
            raise CatalogueError("--deadline must be positive")
        serial = self.recorders is not None or any(
            c.db is not None or c.method != "GET" for c in self.catalogue.cases
        )
        if self.concurrency > 1 and serial:
            raise CatalogueError(
                "--concurrency above 1 needs a catalogue of GET cases without db "
                "checks and no recorders"
            )

    def _redactor(self, headers: Sequence[str], queries: Sequence[str]) -> Redactor:
        replacements = {value: f"[env:{name}]" for name, value in self._secrets.items()}
        for dsn in self.databases or ():
            replacements[dsn] = "[dsn]"
            password = urlsplit(dsn).password
            if password:
                replacements[password] = "[password]"
                replacements[unquote(password)] = "[password]"
        return Redactor(replacements, headers=headers, queries=queries)

    async def __aenter__(self) -> Self:
        self._clients = (
            HTTPClient(allow_private_addresses=True),
            HTTPClient(allow_private_addresses=True),
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._clients is not None:
            for client in self._clients:
                await client.aclose()
            self._clients = None

    async def arun_case(self, case: Case) -> Result:
        """One case against both servers; never raises for a server's fault."""
        target = display_target(case, self.redactor)
        skipped = self._skip_reason(case)
        if skipped:
            return Result(case, "skipped", detail=skipped, target=target)
        try:
            return await self._compare(case, target)
        except Exception as error:  # a defect here must not hide the other cases
            detail = self.redactor.shown(f"{type(error).__name__}: {error}")
            return Result(case, "error", detail=detail, target=target)

    def _skip_reason(self, case: Case) -> str:
        if case.skip:
            return case.skip
        if case.method != "GET" and not self.allow_mutations:
            return SKIP_MUTATION
        if case.db is not None and self.databases is None:
            return SKIP_DB
        return ""

    async def _compare(self, case: Case, target: str) -> Result:
        request = build_request(self.catalogue, case, self._secrets)
        ours = await self._side(0, case, request)
        theirs = await self._side(1, case, request)
        statuses = (
            ours.reply.status if ours.reply else None,
            theirs.reply.status if theirs.reply else None,
        )
        divergence = self.catalogue.divergence_for(case.id)
        if ours.error or theirs.error or ours.reply is None or theirs.reply is None:
            detail = "; ".join(
                f"{label}: {side.error}"
                for label, side in (("ref", ours), ("cand", theirs))
                if side.error
            )
            return Result(case, "error", statuses, (), divergence, detail, target)
        found = self._differences(case, ours, theirs, ours.reply, theirs.reply)
        outcome, divergence = _settle(divergence, found)
        return Result(case, outcome, statuses, tuple(found), divergence, "", target)

    def _differences(
        self, case: Case, ours: _Side, theirs: _Side, left: Reply, right: Reply
    ) -> list[Difference]:
        body = BodyRules(
            any_key_order=case.any_key_order,
            unordered=case.unordered,
            properties=case.body_properties,
            raw=case.raw,
        )
        found = compare_replies(
            left, right, self.catalogue.headers, body, self.redactor
        )
        if ours.rows is not None and theirs.rows is not None:
            rows = BodyRules(unordered=("$",) if case.db and case.db.unordered else ())
            found.extend(
                compare_json(ours.rows, theirs.rows, rows, self.redactor, aspect="db")
            )
        if ours.calls is not None and theirs.calls is not None:
            found.extend(
                recorder.compare_calls(
                    ours.calls, theirs.calls, self.catalogue.headers, self.redactor
                )
            )
        return found

    async def _side(self, index: int, case: Case, request: Request) -> _Side:
        if self._clients is None:
            raise RuntimeError("use the runner as an async context manager")
        client = self._clients[index]
        base = (self.ref, self.cand)[index]
        side = _Side()
        try:
            before = await self._calls(index)
            side.reply = await self._send(client, base, request)
            side.calls = await self._new_calls(index, before)
            if case.db is not None and self.databases is not None:
                side.rows = await self._rows(self.databases[index], case.db)
        except Exception as error:  # one side failing is a result, not a crash
            side.error = self.redactor.shown(f"{type(error).__name__}: {error}")
        return side

    async def _send(self, client: HTTPClient, base: str, request: Request) -> Reply:
        limit = request.timeout
        response = await client.arequest(
            request.method,
            f"{base}{request.target}",
            headers=dict(request.headers),
            data=request.body,
            host=request.host,
            timeouts=Timeouts(connect=min(limit, CONNECT_CAP), read=limit, total=limit),
            retry=Retry(attempts=1),
            follow_redirects=False,
            max_response_bytes=MAX_RESPONSE_BYTES,
        )
        return Reply(response.status, response.header_items, response.body)

    async def _calls(self, index: int) -> list[recorder.Call] | None:
        if self.recorders is None or self._clients is None:
            return None
        return await recorder.aread_calls(
            self._clients[index], self.recorders[index], self.catalogue.default_timeout
        )

    async def _new_calls(
        self, index: int, before: list[recorder.Call] | None
    ) -> list[recorder.Call] | None:
        after = await self._calls(index)
        if before is None or after is None:
            return None
        return recorder.new_calls(before, after)

    async def _rows(self, dsn: str, check: DbCheck) -> list[dict[str, Any]]:
        checked = dbrows.guard(check.query, len(check.params))
        params = [
            p if isinstance(p, bool | int | float) else resolve_value(p, self._secrets)
            for p in check.params
        ]
        try:
            return await dbrows.afetch_rows(dsn, checked, params)
        except dbrows.DbError as error:
            raise dbrows.DbError(f"database: {error}") from None

    async def arun_all(self) -> Report:
        """Every case in catalogue order, within the run deadline.

        On cancellation (Ctrl-C) the cases already finished stay available
        through :meth:`partial_report`."""
        pending = iter(self.catalogue.cases)

        async def worker() -> None:
            for case in pending:
                self._done[case.id] = await self.arun_case(case)

        try:
            async with asyncio.timeout(self.deadline):
                await asyncio.gather(*(worker() for _ in range(self.concurrency)))
        except TimeoutError:
            self._stopped = f"not run: the {self.deadline:g} s deadline was exceeded"
        except asyncio.CancelledError:
            self._stopped = "not run: interrupted"
            self._interrupted = True
            raise
        return self.partial_report()

    async def _alone[T](self, work: Coroutine[Any, Any, T]) -> T:
        async with self:
            return await work

    def run_case(self, case: Case) -> Result:
        """Blocking twin of :meth:`arun_case`: opens its own clients and loop.

        Not for use on a running event loop (await ``arun_case`` there)."""
        refuse_event_loop(self.arun_case)
        return asyncio.run(self._alone(self.arun_case(case)))

    def run_all(self) -> Report:
        """Blocking twin of :meth:`arun_all`."""
        refuse_event_loop(self.arun_all)
        return asyncio.run(self._alone(self.arun_all()))

    def partial_report(self) -> Report:
        """The report of what finished; the rest are ``error`` (not run)."""
        stopped = self._stopped or "not run: interrupted"
        results = tuple(
            self._done.get(case.id)
            or Result(
                case,
                "error",
                detail=stopped,
                target=display_target(case, self.redactor),
            )
            for case in self.catalogue.cases
        )
        return Report(
            self.ref,
            self.cand,
            results,
            interrupted=self._interrupted,
        )
