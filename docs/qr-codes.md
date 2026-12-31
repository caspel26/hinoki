# QR codes

`hinoki.qr` turns text or bytes into the module matrix of a QR code, and draws
it as a plain SVG. It needs no other package.

```python
from hinoki import qr

code = qr.encode("https://example.org/enroll/7f3a", level="M")
image = code.svg(border=4)
assert image.startswith("<svg")
assert code.module(0, 0)
```

## Encode

`qr.encode(data, level="M")` returns a `QrCode` with the smallest version that
holds the data.

* `level` is `L`, `M`, `Q` or `H` (about 7, 15, 25 and 30 percent of the code
  can be damaged). It is raised when that costs no size; `code.level` says which
  level was used.
* Text picks the numeric, alphanumeric or byte mode by itself (UTF-8). `bytes`
  are always written in byte mode.
* Data that does not fit, or text that is not valid Unicode (a lone surrogate),
  raises `ValueError`; the message does not hold the data.

## Draw

`code.svg(border=4, dark="#000000", light="#FFFFFF")` is a complete SVG
document, one unit per module. Scanners expect a border of 4 modules. Colours
are `#RGB`, `#RRGGBB` or `#RRGGBBAA`; anything else raises `ValueError`, since a
colour is written into the document.

For another style (rounded corners, a logo, a gradient), draw the matrix
yourself from `code.size` and `code.module(x, y)`. A logo covers modules: use
level `H` and test with a real scanner.

```python
from hinoki import qr

code = qr.encode("WIFI:S:guest;;", level="H")
dots = "".join(
    f'<circle cx="{x + 0.5}" cy="{y + 0.5}" r="0.5"/>'
    for y in range(code.size)
    for x in range(code.size)
    if code.module(x, y)
)
assert dots
```

A QR code often carries a secret, such as the `otpauth://` URI of a new second
factor. Send such an image only to its owner, over TLS, and do not cache or log
it.
