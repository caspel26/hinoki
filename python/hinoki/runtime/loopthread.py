"""An event loop on its own thread that holds an application's modules open,
for callers that have no loop of their own (the shell, ``app.blocking()``)."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import TYPE_CHECKING, Any

from hinoki.errors import ShutdownError, StartupError
from hinoki.events import EventBus
from hinoki.modules import ModuleContext
from hinoki.runtime.executor import SyncExecutor
from hinoki.runtime.lifespan import Lifespan

if TYPE_CHECKING:  # the application imports this module
    from hinoki.app import Hinoki


class LoopThread:
    """Keep module resources and a single event loop alive until ``close``.

    Application startup and shutdown hooks are not run."""

    def __init__(
        self,
        app: Hinoki,
        *,
        label: str,
        log: logging.Logger,
        events: EventBus | None = None,
    ) -> None:
        self.app = app
        self.label = label
        self.log = log
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(
            target=self._run_loop,
            name=f"hinoki-{label.replace(' ', '-')}-loop",
            daemon=True,
        )
        self.context = ModuleContext(app.settings)
        self.executor = SyncExecutor(app.runtime.sync_workers, app.runtime.sync_queue)
        self.lifespan = Lifespan(
            app.modules, self.context, self.executor, app.runtime, events=events
        )

    def start(self) -> None:
        """Start the loop and app modules, cleaning up when startup fails."""
        self.thread.start()
        self.ready.wait()
        startup_timeout = (
            self.app.runtime.startup_timeout
            + (2 + len(self.lifespan.modules)) * self.app.runtime.shutdown_timeout
            + 0.1
        )
        future = self._submit(self.lifespan.startup())
        try:
            future.result(timeout=startup_timeout)
        except FutureTimeout as error:
            future.cancel()
            stopped = self._stop_loop()
            cause = TimeoutError(f"{self.label} startup exceeded its deadline")
            if not stopped:
                cause.add_note(
                    f"the {self.label} event loop did not stop after cancellation"
                )
            raise StartupError("<lifespan>", cause) from error
        except BaseException:
            if not self._stop_loop():
                self.log.error(
                    "%s event loop did not stop after startup failure", self.label
                )
            raise

    def close(self) -> None:
        """Close module resources before stopping the event loop thread."""
        if not self.thread.is_alive():
            return
        causes: list[BaseException] = []
        timeout = (2 + len(self.lifespan.modules)) * self.app.runtime.shutdown_timeout
        try:
            self._submit(self.lifespan.shutdown()).result(timeout=timeout + 0.1)
        except FutureTimeout:
            causes.append(
                TimeoutError(f"{self.label} resource shutdown exceeded its deadline")
            )
        except ShutdownError as error:
            causes.extend(error.causes)
        except BaseException as error:
            causes.append(error)
        finally:
            if not self._stop_loop():
                causes.append(
                    TimeoutError(
                        f"{self.label} event loop did not stop by its deadline"
                    )
                )
        if causes:
            raise ShutdownError(causes)

    def _submit(self, coroutine: Coroutine[Any, Any, Any]) -> Future[Any]:
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()
        try:
            self._cancel_pending_tasks()
        except BaseException:
            self.log.exception(
                "unexpected error while closing the %s event loop", self.label
            )
        finally:
            self.loop.close()

    def _cancel_pending_tasks(self) -> None:
        """Cancel user tasks and bound cleanup by the app shutdown deadline."""
        pending = asyncio.all_tasks(self.loop)
        done, pending = self._cancel_and_wait(pending)
        if pending:
            finished, pending = self._cancel_and_wait(pending)
            done.update(finished)
        if done:
            self.loop.run_until_complete(asyncio.gather(*done, return_exceptions=True))
        if pending:
            self.log.warning(
                "abandoning %d %s task(s) after the shutdown timeout",
                len(pending),
                self.label,
            )
        if not pending:
            shutdown = self.loop.create_task(self.loop.shutdown_asyncgens())
            done, pending = self.loop.run_until_complete(
                asyncio.wait({shutdown}, timeout=self.app.runtime.shutdown_timeout)
            )
            if done:
                try:
                    shutdown.result()
                except BaseException:
                    self.log.exception("error closing %s async generators", self.label)
            else:
                shutdown.cancel()
                self.log.warning(
                    "async generator cleanup exceeded the shutdown timeout"
                )

    def _cancel_and_wait(
        self, tasks: set[asyncio.Task[Any]]
    ) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        """Request cancellation, then wait at most one shutdown timeout."""
        if not tasks:
            return set(), set()
        for task in tasks:
            task.cancel()
        return self.loop.run_until_complete(
            asyncio.wait(tasks, timeout=self.app.runtime.shutdown_timeout)
        )

    def _stop_loop(self) -> bool:
        self.loop.call_soon_threadsafe(self.loop.stop)
        join_timeout = self.app.runtime.shutdown_timeout * 2 + 0.1
        self.thread.join(timeout=join_timeout)
        return not self.thread.is_alive()
