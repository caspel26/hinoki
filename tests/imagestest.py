"""``hinoki.images``: what is accepted, and the PNG written back."""

import asyncio
import struct
import threading
import zlib

import pytest

from hinoki import images
from tests import imagesamples as samples

PROCESSOR = images.ImageProcessor()
FORMATS = ["JPEG", "GIF", "WEBP", "BMP"]


def png(width: int, height: int, pixels: list[bytes], *, colour: int = 2) -> bytes:
    """An 8 bit PNG; ``pixels`` row by row, ``colour`` 2 is RGB and 6 RGBA."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        check = struct.pack(">I", zlib.crc32(kind + body))
        return struct.pack(">I", len(body)) + kind + body + check

    head = struct.pack(">IIBBBBB", width, height, 8, colour, 0, 0, 0)
    rows = b"".join(
        b"\x00" + b"".join(pixels[y * width : (y + 1) * width]) for y in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def header(data: bytes) -> tuple[int, int, int]:
    """Width, height and colour type of a written PNG."""
    width, height, _, colour = struct.unpack(">IIBB", data[16:26])
    return width, height, colour


RED = png(4, 2, [b"\xff\x00\x00"] * 8)


@pytest.mark.parametrize("name", FORMATS)
def test_each_format_is_read_and_written_as_png(name: str) -> None:
    content = getattr(samples, name)
    assert PROCESSOR.read(content) == images.ImageInfo(name, 6, 4)  # type: ignore[arg-type]
    assert header(PROCESSOR.to_png(content))[:2] == (6, 4)


def test_png_is_read() -> None:
    assert PROCESSOR.read(RED) == images.ImageInfo("PNG", 4, 2)


def test_cmyk_is_written_as_rgb() -> None:
    assert header(PROCESSOR.to_png(samples.CMYK)) == (6, 4, 2)


def test_exif_orientation_turns_the_picture() -> None:
    assert PROCESSOR.read(samples.ROTATED).width == 4
    assert PROCESSOR.read(samples.ROTATED, orient=False).width == 6
    assert header(PROCESSOR.to_png(samples.ROTATED))[:2] == (4, 6)


@pytest.mark.parametrize("name", FORMATS)
@pytest.mark.parametrize("keep", [0.5, 0.95])
def test_a_cut_file_is_refused(name: str, keep: float) -> None:
    content = getattr(samples, name)
    with pytest.raises(images.ImageError):
        PROCESSOR.read(content[: int(len(content) * keep)])


@pytest.mark.parametrize(
    "content", [b"", b"text", b"\x00" * 100, b"II*\x00" + bytes(40), RED[:40]]
)
def test_other_content_is_refused(content: bytes) -> None:
    with pytest.raises(images.ImageError, match="not a readable image"):
        PROCESSOR.to_png(content)


def test_sides_are_bounded_before_the_pixels_are_read() -> None:
    with pytest.raises(images.ImageTooLarge):
        images.ImageProcessor(max_side=3).read(RED)
    huge = RED[:16] + struct.pack(">II", 60_000, 60_000) + RED[24:29]
    huge += struct.pack(">I", zlib.crc32(huge[12:])) + RED[33:]
    with pytest.raises(images.ImageTooLarge):
        PROCESSOR.read(huge)


@pytest.mark.parametrize(
    ("size", "longest", "expected"),
    [((4, 2), 128, (128, 64)), ((2, 4), 2, (1, 2)), ((1, 500), 128, (1, 128))],
)
def test_the_longest_side_is_scaled_up_and_down(
    size: tuple[int, int], longest: int, expected: tuple[int, int]
) -> None:
    width, height = size
    content = png(width, height, [b"abc"] * (width * height))
    assert header(PROCESSOR.to_png(content, longest_side=longest))[:2] == expected


def test_square_pads_with_transparency() -> None:
    assert header(PROCESSOR.to_png(RED, square=True)) == (4, 4, 6)
    assert header(PROCESSOR.to_png(RED, square=True, longest_side=8)) == (8, 8, 6)


def test_data_after_a_jpeg_is_ignored() -> None:
    trailing = bytes(100) + b"\xff\xda\x00\x02" + bytes(100)
    assert PROCESSOR.read(samples.JPEG + trailing).width == 6


def test_pixels_are_bounded_for_every_picture_built() -> None:
    small = images.ImageProcessor(max_pixels=8)
    assert small.read(RED).width == 4
    for arguments in ({"square": True}, {"longest_side": 8}):
        with pytest.raises(images.ImageTooLarge):
            small.to_png(RED, **arguments)
    with pytest.raises(images.ImageTooLarge):
        images.ImageProcessor(max_pixels=7).read(RED)
    with pytest.raises(ValueError, match="max_pixels"):
        images.ImageProcessor(max_pixels=0)


def test_an_rgb_colour_profile_is_kept() -> None:
    profile = bytes(16) + b"RGB " + bytes(108)

    def with_profile(data: bytes) -> bytes:
        body = b"name\x00\x00" + zlib.compress(data)
        check = struct.pack(">I", zlib.crc32(b"iCCP" + body))
        return (
            RED[:33] + struct.pack(">I", len(body)) + b"iCCP" + body + check + RED[33:]
        )

    assert b"iCCP" in PROCESSOR.to_png(with_profile(profile))
    grey = profile.replace(b"RGB ", b"GRAY")
    assert b"iCCP" not in PROCESSOR.to_png(with_profile(grey))


async def test_close_lets_queued_pictures_finish() -> None:
    release = threading.Event()
    processor = images.ImageProcessor(threads=1)
    first = asyncio.create_task(processor._run(lambda _: release.wait(), b""))
    queued = asyncio.create_task(processor.aread(RED))
    gone = asyncio.create_task(processor.aread(RED))
    await asyncio.sleep(0.05)
    gone.cancel()
    await asyncio.sleep(0)
    processor.close()
    release.set()
    assert (await queued).width == 4
    await first
    assert processor.pending == 0


@pytest.mark.parametrize("longest", [0, images.LARGEST_SIDE + 1])
def test_wrong_bounds_are_refused(longest: int) -> None:
    with pytest.raises(ValueError, match="longest_side"):
        PROCESSOR.to_png(RED, longest_side=longest)
    with pytest.raises(ValueError, match="max_side"):
        images.ImageProcessor(max_side=longest)
    with pytest.raises(ValueError, match="at least 1"):
        images.ImageProcessor(threads=0)


async def test_async_calls_are_bounded() -> None:
    release = threading.Event()
    with images.ImageProcessor(threads=1, max_pending=1) as processor:
        assert (await processor.aread(RED)).width == 4
        waiting = asyncio.create_task(processor._run(lambda _: release.wait(), b""))
        await asyncio.sleep(0)
        with pytest.raises(images.ImagesBusy):
            await processor.ato_png(RED)
        release.set()
        await waiting
        assert header(await processor.ato_png(RED, longest_side=2))[:2] == (2, 1)
    processor.close()
