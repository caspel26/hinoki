"""``Chart`` blocks and linked stat cards."""

import math
import re
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from hinoki import admin
from hinoki.admin.charts import chart_html
from hinoki.admin.components import Components
from hinoki.admin.pages import render_block
from hinoki.admin.templates import Templates

DAYS = (date(2026, 3, 1), date(2026, 3, 2))


def drawn(chart: admin.Chart) -> str:
    return str(chart_html(chart))


def heights(html: str, series: int) -> list[float]:
    found = re.findall(rf'<rect class="hn-series-{series}"[^>]*height="([\d.]+)"', html)
    return [float(value) for value in found]


def test_bars_are_proportional_and_listed_in_the_table() -> None:
    html = drawn(admin.Chart("bar", DAYS, {"Ratings": [5, 10]}, title="Per day"))

    assert heights(html, 1) == [100.0, 200.0]
    assert '<th scope="row">2026-03-02</th><td>10</td>' in html
    assert 'role="img" aria-label="Per day"' in html
    assert "<title>2026-03-01 · Ratings: 5</title>" in html
    assert "hn-chart-legend" not in html


def test_two_series_get_a_legend_and_their_own_color() -> None:
    html = drawn(admin.Chart("line", DAYS, {"New": [1, 2], "Closed": [2, 1]}))

    assert "hn-chart-legend" in html
    assert 'class="hn-chart-line hn-series-1"' in html
    assert 'class="hn-chart-line hn-series-2"' in html
    assert 'aria-label="New, Closed"' in html


def test_negative_values_hang_below_zero() -> None:
    html = drawn(admin.Chart("bar", DAYS, {"Net": [-5, 5]}))

    assert re.findall(r'<rect class="hn-series-1" x="[\d.]+" y="([\d.]+)"', html) == [
        "100.00",
        "0.00",
    ]
    assert heights(html, 1) == [100.0, 100.0]


@pytest.mark.parametrize("kind", ["bar", "line"])
def test_all_zero_values_draw_without_error(kind: Any) -> None:
    html = drawn(admin.Chart(kind, DAYS, {"Ratings": [0, 0]}))

    assert "nan" not in html
    assert "<td>0</td>" in html


def test_a_single_point_is_a_dot() -> None:
    html = drawn(admin.Chart("line", ["today"], {"Ratings": [3]}))

    assert "hn-chart-dot" in html
    assert ' h0"' in html


def test_decimals_and_large_numbers_are_readable() -> None:
    html = drawn(
        admin.Chart("bar", ["a", "b"], {"Paid": [Decimal("1234.50"), 2_000_000]})
    )

    assert "<td>1,234.50</td><" in html
    assert "<td>2,000,000</td>" in html


def test_no_labels_shows_the_empty_message() -> None:
    html = drawn(admin.Chart("bar", [], {"Ratings": []}, empty="No ratings yet."))

    assert "No ratings yet." in html
    assert "<svg" not in html


def test_every_text_is_escaped() -> None:
    html = drawn(
        admin.Chart(
            "bar",
            ['<script>"x"', "b"],
            {"<b>one</b>": [1, 2], "two": [1, 2]},
            title='"><img src=x>',
        )
    )

    assert "<script>" not in html
    assert "<b>" not in html
    assert "<img" not in html


@pytest.mark.parametrize(
    ("kind", "labels", "series", "error"),
    [
        ("pie", ["a"], {"s": [1]}, ValueError),
        ("bar", ["a"], {}, ValueError),
        ("bar", ["a"], {str(n): [1] for n in range(5)}, ValueError),
        ("bar", ["a"] * 101, {"s": [1] * 101}, ValueError),
        ("bar", ["a", "b"], {"s": [1]}, ValueError),
        ("bar", ["a"], {"s": [math.nan]}, ValueError),
        ("bar", ["a"], {"s": [math.inf]}, ValueError),
        ("bar", ["a"], {"s": [10**400]}, ValueError),
        ("bar", ["a", "b"], {"s": [1e308, -1e308]}, ValueError),
        ("bar", ["a"], {"s": [Decimal("NaN")]}, ValueError),
        ("bar", ["a"], {"s": [None]}, TypeError),
        ("bar", ["a"], {"s": ["1"]}, TypeError),
        ("bar", ["a"], {"s": [True]}, TypeError),
    ],
)
def test_a_chart_that_cannot_be_drawn_is_refused(
    kind: Any, labels: Any, series: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        admin.Chart(kind, labels, series)


def test_a_chart_is_a_page_block() -> None:
    chart = admin.Chart("bar", DAYS, {"Ratings": [1, 2]})

    assert 'class="hn-chart"' in str(render_block(None, chart))  # type: ignore[arg-type]


def card(href: str) -> str:
    return str(Components(Templates()).stat(admin.Stat("Users", 3, href=href)))


@pytest.mark.parametrize(
    "href", ["/admin/users", "/admin/users?q=a&page=2", "https://example.com/x"]
)
def test_a_stat_with_a_safe_address_is_a_link(href: str) -> None:
    html = card(href)

    assert html.startswith('<a class="hn-statlink" href="')
    assert ("noopener" in html) == href.startswith("https")
    assert "&page" not in html


@pytest.mark.parametrize(
    "href",
    ["", "javascript:alert(1)", "//evil.example", "/\\evil.example", "data:x", "/a b"],
)
def test_a_stat_with_any_other_address_is_only_a_card(href: str) -> None:
    assert "<a " not in card(href)
