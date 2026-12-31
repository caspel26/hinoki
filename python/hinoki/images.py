"""Check uploaded pictures and write them back as PNG, decoded in Rust.

PNG, JPEG, GIF, WEBP and BMP, told apart by their content. The whole file is
decoded (the first frame of an animation), so a cut one is refused; sides and
pixels are bounded from the header first. A new PNG drops metadata, except an
RGB colour profile, and anything hidden after the picture.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import threading
import weakref
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal, Self, cast

from hinoki import core
from hinoki.errors import APIError

__all__ = ["ImageError", "ImageInfo", "ImageProcessor", "ImageTooLarge", "ImagesBusy"]

MAX_SIDE = 8192
LARGEST_SIDE = 16384  # the highest max_side and longest_side accepted
MAX_PIXELS = 25_000_000
LARGEST_PIXELS = 100_000_000
Format = Literal["PNG", "JPEG", "GIF", "WEBP", "BMP"]


class ImageError(ValueError):
    """The content is not a readable image of an accepted format."""


class ImageTooLarge(ImageError):
    """A side is past ``max_side``, or a picture has more than ``max_pixels``."""


class ImagesBusy(APIError):
    """Too many pictures are waiting (HTTP 503)."""

    status = 503
    code = "overloaded"
    message = "The server is busy; try again shortly."


@dataclasses.dataclass(frozen=True, slots=True)
class ImageInfo:
    """Format and size as displayed (after the EXIF orientation)."""

    format: Format
    width: int
    height: int


def _checked_side(name: str, value: int) -> int:
    if not 1 <= value <= LARGEST_SIDE:
        raise ValueError(f"{name} is 1 to {LARGEST_SIDE}")
    return value


def _call[Result](work: Callable[..., Result], *arguments: Any) -> Result:
    try:
        return work(*arguments)
    except OverflowError as error:
        raise ImageTooLarge(str(error)) from None
    except ValueError as error:
        raise ImageError(str(error)) from None


class ImageProcessor:
    """Decoding and resizing off the event loop, bounded.

    ``threads`` pictures are worked on at once and ``max_pending`` may wait or
    run; beyond that ``aread``/``ato_png`` raise ``ImagesBusy`` (503). A task
    cancelled while its picture is decoded frees its slot but the thread
    finishes. ``read``/``to_png`` block and are not bounded. The pool starts
    with the first async call and stops with ``close()`` (or a ``with`` block).

    ``max_side`` bounds each side of an accepted picture. ``max_pixels`` bounds
    the picture, the canvas of ``square=True`` and the result of
    ``longest_side``; one call takes up to about 20 bytes per pixel.
    """

    def __init__(
        self,
        *,
        threads: int = 2,
        max_pending: int = 16,
        max_side: int = MAX_SIDE,
        max_pixels: int = MAX_PIXELS,
    ) -> None:
        if threads < 1 or max_pending < 1:
            raise ValueError("threads and max_pending must be at least 1")
        self.threads = threads
        self.max_pending = max_pending
        self.max_side = _checked_side("max_side", max_side)
        if not 1 <= max_pixels <= LARGEST_PIXELS:
            raise ValueError(f"max_pixels is 1 to {LARGEST_PIXELS}")
        self.max_pixels = max_pixels
        self.pending = 0
        self._pool: ThreadPoolExecutor | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None
        self._pool_lock = threading.Lock()

    def read(self, content: bytes, *, orient: bool = True) -> ImageInfo:
        """Format and size of a picture that decodes."""
        name, width, height = _call(
            core.image_info, content, self.max_side, self.max_pixels, orient
        )
        return ImageInfo(cast("Format", name), width, height)

    def to_png(
        self,
        content: bytes,
        *,
        longest_side: int | None = None,
        square: bool = False,
        orient: bool = True,
    ) -> bytes:
        """The picture as an 8 bit RGB or RGBA PNG.

        ``square`` first centres it on a transparent square. ``longest_side``
        scales it, up or down, so that its longest side has that length.
        ``orient`` applies the EXIF orientation. Animations give one frame."""
        if longest_side is not None:
            _checked_side("longest_side", longest_side)
        return _call(
            core.image_png,
            content,
            self.max_side,
            self.max_pixels,
            orient,
            longest_side,
            square,
        )

    async def aread(self, content: bytes, *, orient: bool = True) -> ImageInfo:
        work = functools.partial(self.read, orient=orient)
        return cast("ImageInfo", await self._run(work, content))

    async def ato_png(
        self,
        content: bytes,
        *,
        longest_side: int | None = None,
        square: bool = False,
        orient: bool = True,
    ) -> bytes:
        work = functools.partial(
            self.to_png, longest_side=longest_side, square=square, orient=orient
        )
        return cast("bytes", await self._run(work, content))

    async def _run(self, work: Callable[[bytes], object], content: bytes) -> object:
        if self.pending >= self.max_pending:
            raise ImagesBusy
        self.pending += 1
        # A cancelled call leaves its item queued: it must not keep the upload.
        held = [content]
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self._threads, lambda: work(held.pop())
            )
        finally:
            held.clear()
            self.pending -= 1

    @property
    def _threads(self) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                pool = ThreadPoolExecutor(
                    self.threads, thread_name_prefix="hinoki-image"
                )
                self._pool = pool
                self._finalizer = weakref.finalize(self, pool.shutdown, wait=False)
            return self._pool

    def close(self) -> None:
        """Stop the threads once the queued pictures are done. Idempotent; a
        later async call starts a new pool."""
        with self._pool_lock:
            pool, self._pool = self._pool, None
            finalizer, self._finalizer = self._finalizer, None
        if finalizer is not None:
            finalizer.detach()
        if pool is not None:
            pool.shutdown(wait=False)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
