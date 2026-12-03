"""Persistent-loop runtime and top-level-await console for ``hinoki shell``."""

from __future__ import annotations

import ast
import asyncio
import codeop
import functools
import inspect
import logging
import traceback
from collections.abc import Callable
from types import CodeType
from typing import TextIO

from hinoki.app import Hinoki
from hinoki.runtime.loopthread import LoopThread
from hinoki.runtime.services import bound_services

log = logging.getLogger("hinoki.shell")


class _EvaluationError(Exception):
    """Carry user-raised BaseExceptions without letting asyncio stop the loop."""

    def __init__(self, cause: BaseException) -> None:
        self.cause = cause
        super().__init__(str(cause))


class ShellRuntime(LoopThread):
    """Keep module resources and a single event loop alive for the session."""

    def __init__(self, app: Hinoki) -> None:
        super().__init__(app, label="shell", log=log)
        self.namespace: dict[str, object] = {}

    def start(self, namespace: dict[str, object] | None = None) -> None:
        """Start the loop and app modules, cleaning up when startup fails."""
        self.namespace = {} if namespace is None else namespace
        super().start()

    async def evaluate(self, code: CodeType) -> None:
        """Evaluate one compiled cell in the persistent shell namespace."""
        with bound_services(self.context, self.executor.run):
            try:
                result = eval(code, self.namespace)  # noqa: S307 - this is the Python REPL
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                raise _EvaluationError(error) from None

    def run_cell(self, code: CodeType) -> None:
        """Run a compiled cell on the owned loop and propagate its exception."""
        future = self._submit(self.evaluate(code))
        try:
            future.result()
        except KeyboardInterrupt:
            future.cancel()
            raise


def run_console(
    runtime: ShellRuntime,
    *,
    read: Callable[[str], str] = input,
    output: TextIO,
    prompts: tuple[str, str] = (">>> ", "... "),
) -> None:
    """Compile multiline Python cells and keep the prompt usable after errors."""
    compiler = codeop.CommandCompiler()
    compiler.compiler.flags |= ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    source = ""
    while True:
        try:
            line = read(prompts[1] if source else prompts[0])
        except EOFError:
            return
        except KeyboardInterrupt:
            print("^C", file=output)
            return
        source += line + "\n"
        try:
            compiled = compiler(source, "<hinoki-shell>", "single")
        except (SyntaxError, OverflowError, ValueError):
            traceback.print_exc(file=output)
            source = ""
            continue
        if compiled is None:
            continue
        source = ""
        if _run_compiled(runtime, compiled, output):
            return


def terminal_reader(stdin: TextIO, stdout: TextIO) -> Callable[[str], str]:
    """Build an input function that prints prompts to the selected terminal."""
    return functools.partial(_read_line, stdin, stdout)


def _read_line(stdin: TextIO, stdout: TextIO, prompt: str) -> str:
    print(prompt, end="", file=stdout, flush=True)
    line = stdin.readline()
    if not line:
        raise EOFError
    return line.rstrip("\r\n")


def _run_compiled(runtime: ShellRuntime, compiled: CodeType, output: TextIO) -> bool:
    """Run one cell; ``True`` when it asked to leave the shell (``exit()``)."""
    try:
        runtime.run_cell(compiled)
    except _EvaluationError as error:
        if isinstance(error.cause, SystemExit):
            return True
        if isinstance(error.cause, KeyboardInterrupt):
            print("KeyboardInterrupt", file=output)
        else:
            traceback.print_exception(error.cause, file=output)
    except KeyboardInterrupt:
        print("KeyboardInterrupt", file=output)
    except BaseException:
        traceback.print_exc(file=output)
    return False
