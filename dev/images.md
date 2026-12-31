# Images

`hinoki.images` checks an uploaded picture and writes it back as PNG. It reads
PNG, JPEG, GIF, WEBP and BMP, told apart by their content, never by the file
name or the declared content type. It needs no other package.

Create one `ImageProcessor` per worker and close it at shutdown, then use the
async methods in handlers: decoding uses the CPU and runs on the processor's
threads.

```python
import asyncio

from hinoki import images

# A 1x1 PNG stands in for an upload.
upload = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c63f8cfc0f01f00050001ff89993d1d"
    "0000000049454e44ae426082"
)


async def main() -> None:
    with images.ImageProcessor(threads=2, max_pending=16) as processor:
        info = await processor.aread(upload)
        assert (info.format, info.width, info.height) == ("PNG", 1, 1)
        avatar = await processor.ato_png(upload, longest_side=128, square=True)
        assert processor.read(avatar).width == 128


asyncio.run(main())
```

In a handler the bytes are `UploadedFile.content`; see
[request bodies](https://hinoki.caspel.dev/dev/codecs.md). Scripts and sync handlers call `read` and `to_png`.

## Check

`read` / `aread` decode the file (the first frame of an animation) and return `ImageInfo(format, width,
height)`. A cut or unreadable file, and any other format, raises
`images.ImageError` (a `ValueError`). Rules on the size, such as "exactly
128x128", are a comparison on the result.

## Write

`to_png` / `ato_png` return an 8 bit RGB or RGBA PNG.

| Argument | Effect |
|---|---|
| `square=True` | centres the picture on a transparent square first |
| `longest_side=N` | scales up or down so the longest side is `N`; the other is at least 1 |
| `orient=False` | ignores the EXIF orientation, applied by default (`read` too) |

An animated GIF, WEBP or PNG gives its first frame. CMYK and 16 bit pictures are
converted. An RGB colour profile is kept, so wide gamut photos keep their
colours; no other metadata and nothing appended to the original file is, so store
the result, not the upload. A CMYK picture is converted without its profile.

## Limits

* `max_side` (default 8192, at most 16384) is checked from the header, before any
  pixel is decoded; a longer side raises `images.ImageTooLarge`.
* `max_pixels` (default 25,000,000, at most 100,000,000) bounds the picture, the
  canvas of `square=True` and the result of `longest_side`. One call takes up to
  about 20 bytes per pixel, so size a worker for
  `threads * max_pixels * 20` bytes: about 1 GB with the defaults. Lower
  `max_pixels` when your uploads are small, for example to `4_000_000` for
  avatars.
* `threads` pictures are worked on at once and `max_pending` may wait or run;
  beyond that the async methods raise `images.ImagesBusy` (HTTP 503). `read` and
  `to_png` are not bounded.
* A GIF must end with its trailer byte. A JPEG may carry data after its end
  marker, as phone "motion photos" do.
* Bound the upload itself with the [request body limit](https://hinoki.caspel.dev/dev/settings.md).
