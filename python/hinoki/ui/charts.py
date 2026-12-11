"""``Chart``: a bar or line chart drawn on the server as SVG, with its numbers in
a table below. No script runs in the browser."""

from __future__ import annotations

import dataclasses
import math
import numbers
import types
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Literal

from hinoki.ui.blocks import Block
from hinoki.ui.templates import Raw, escape

MAX_POINTS = 100
MAX_SERIES = 4  # one fixed color each
WIDTH, HEIGHT = 600, 200
BAR_SHARE = 0.7  # how much of a label's slot its bars fill
BAR_LIMIT = 40.0
VALUE_LIMIT = 1e300  # beyond it the axis arithmetic overflows

type Number = int | float | Decimal


@dataclasses.dataclass(frozen=True, slots=True)
class Chart(Block):
    """A block that plots numbers: ``Chart("bar", days, {"Ratings": counts})``.

    ``kind`` is ``"bar"`` or ``"line"``. ``labels`` name the points along the
    bottom (shown with ``str``) and each of the up to four ``series`` holds one
    number per label. At most 100 labels."""

    kind: Literal["bar", "line"]
    labels: Sequence[object]
    series: Mapping[str, Sequence[Number]]
    title: str = ""
    empty: str = "Nothing to show."

    def __post_init__(self) -> None:
        if self.kind not in ("bar", "line"):
            raise ValueError(f'a Chart is "bar" or "line", not {self.kind!r}')
        labels = tuple(str(label) for label in self.labels)
        if len(labels) > MAX_POINTS:
            raise ValueError(f"a Chart shows at most {MAX_POINTS} labels")
        if not 1 <= len(self.series) <= MAX_SERIES:
            raise ValueError(f"a Chart needs 1 to {MAX_SERIES} series")
        series = {
            name: checked_series(name, values, len(labels))
            for name, values in self.series.items()
        }
        object.__setattr__(self, "labels", labels)
        object.__setattr__(self, "series", types.MappingProxyType(series))


def checked_series(
    name: str, values: Sequence[Number], length: int
) -> tuple[Number, ...]:
    found = tuple(values)
    if len(found) != length:
        raise ValueError(
            f"Chart series {name!r} has {len(found)} values for {length} labels"
        )
    for value in found:
        real = isinstance(value, numbers.Real | Decimal)
        if not real or isinstance(value, bool):
            raise TypeError(
                f"Chart series {name!r} holds {type(value).__name__}, not a number"
            )
        if not drawable(value):
            raise ValueError(
                f"Chart series {name!r} holds a value that is not finite or too large"
            )
    return found


def drawable(value: Number) -> bool:
    try:
        return math.isfinite(value) and abs(float(value)) <= VALUE_LIMIT
    except OverflowError:  # an int too large for a float
        return False


def number_text(value: Number) -> str:
    if value == int(value):
        return f"{int(value):,}"
    return f"{value:,.2f}"


@dataclasses.dataclass(frozen=True, slots=True)
class Scale:
    """The value axis: it always includes zero."""

    low: float
    high: float

    @classmethod
    def of(cls, chart: Chart) -> Scale:
        values = [float(v) for found in chart.series.values() for v in found]
        low, high = min(0.0, *values), max(0.0, *values)
        return cls(low, high if high > low else low + 1)

    def y(self, value: Number) -> float:
        return HEIGHT - (float(value) - self.low) / (self.high - self.low) * HEIGHT


def bars(chart: Chart, scale: Scale) -> str:
    slot = WIDTH / len(chart.labels)
    width = min(slot * BAR_SHARE / len(chart.series), BAR_LIMIT)
    start = (slot - width * len(chart.series)) / 2
    zero = scale.y(0)
    marks = []
    for number, values in enumerate(chart.series.values(), 1):
        for index, value in enumerate(values):
            x = index * slot + start + (number - 1) * width
            top = min(scale.y(value), zero)
            height = abs(scale.y(value) - zero)
            marks.append(
                f'<rect class="hn-series-{number}" x="{x:.2f}" y="{top:.2f}" '
                f'width="{width:.2f}" height="{height:.2f}" fill="currentColor"/>'
            )
    return "".join(marks)


def lines(chart: Chart, scale: Scale) -> str:
    slot = WIDTH / len(chart.labels)
    marks = []
    for number, values in enumerate(chart.series.values(), 1):
        points = [
            f"{(index + 0.5) * slot:.2f} {scale.y(value):.2f}"
            for index, value in enumerate(values)
        ]
        # A single point is a zero-length stroke, drawn as a dot by its round cap.
        dot = " hn-chart-dot" if len(points) == 1 else ""
        path = "M" + " L".join(points) + (" h0" if dot else "")
        marks.append(
            f'<path class="hn-chart-line hn-series-{number}{dot}" d="{path}" '
            'fill="none" stroke="currentColor" vector-effect="non-scaling-stroke"/>'
        )
    return "".join(marks)


def hover_columns(chart: Chart) -> str:
    """One invisible column per label, whose tooltip lists every series."""
    slot = WIDTH / len(chart.labels)
    columns = []
    for index, label in enumerate(chart.labels):
        values = ", ".join(
            f"{name}: {number_text(found[index])}"
            for name, found in chart.series.items()
        )
        columns.append(
            f'<rect class="hn-chart-hover" x="{index * slot:.2f}" y="0" '
            f'width="{slot:.2f}" height="{HEIGHT}">'
            f"<title>{escape(f'{label} · {values}')}</title></rect>"
        )
    return "".join(columns)


def legend(chart: Chart) -> str:
    if len(chart.series) == 1:
        return ""
    items = "".join(
        f'<li><svg class="hn-chart-key hn-series-{number}" viewBox="0 0 8 8" '
        'aria-hidden="true"><rect width="8" height="8" rx="2" fill="currentColor"/>'
        f"</svg>{escape(name)}</li>"
        for number, name in enumerate(chart.series, 1)
    )
    return f'<ul class="hn-chart-legend">{items}</ul>'


def data_table(chart: Chart) -> str:
    head = "".join(f'<th scope="col">{escape(name)}</th>' for name in chart.series)
    rows = []
    for index, label in enumerate(chart.labels):
        cells = "".join(
            f"<td>{number_text(found[index])}</td>" for found in chart.series.values()
        )
        rows.append(f'<tr><th scope="row">{escape(label)}</th>{cells}</tr>')
    return (
        '<details class="hn-chart-data"><summary>Show data</summary>'
        '<div class="hn-table-wrap"><table class="hn-table hn-chart-table"><thead><tr>'
        '<th scope="col"><span class="hn-visually-hidden">Label</span></th>'
        f"{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div></details>"
    )


def plot(chart: Chart) -> str:
    scale = Scale.of(chart)
    marks = bars(chart, scale) if chart.kind == "bar" else lines(chart, scale)
    name = chart.title or ", ".join(chart.series)
    zero = f"{scale.y(0):.2f}"
    ends = [chart.labels[0]]
    if len(chart.labels) > 1:
        ends.append(chart.labels[-1])
    bottom = "".join(f"<span>{escape(label)}</span>" for label in ends)
    return (
        '<div class="hn-chart-plot"><div class="hn-chart-scale" aria-hidden="true">'
        f"<span>{number_text(scale.high)}</span>"
        f"<span>{number_text(scale.low)}</span></div>"
        f'<svg class="hn-chart-svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'preserveAspectRatio="none" role="img" aria-label="{escape(name)}">'
        f'<line class="hn-chart-zero" x1="0" x2="{WIDTH}" y1="{zero}" y2="{zero}" '
        'vector-effect="non-scaling-stroke"/>'
        f"{marks}{hover_columns(chart)}</svg>"
        f'<div class="hn-chart-x" aria-hidden="true">{bottom}</div></div>'
    )


def chart_html(chart: Chart) -> Raw:
    caption = (
        f'<figcaption class="hn-chart-title">{escape(chart.title)}</figcaption>'
        if chart.title
        else ""
    )
    if not chart.labels:
        body = f'<p class="hn-page-text">{escape(chart.empty)}</p>'
    else:
        body = legend(chart) + plot(chart) + data_table(chart)
    return Raw(f'<figure class="hn-chart">{caption}{body}</figure>')
