"""Block functions shared by the admin and the public pages.

They take values and return ``hinoki.ui`` blocks; the admin's blocks are the
same classes (``admin.Table is ui.Table``), so one function serves both.
"""

from collections.abc import Sequence

from hinoki import ui

from .models import Post


def results(
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    empty: str,
    limit: int,
) -> ui.Section:
    """A results card: a table and how many rows it can show."""
    return ui.Section(
        "Matches",
        ui.Table(columns, rows, empty=empty),
        ui.Text(f"At most {limit} results are shown."),
    )


def state(post: Post) -> ui.Badge:
    """Whether a post is published."""
    if post.published:
        return ui.Badge("Published", ui.Tone.OK)
    return ui.Badge("Draft", ui.Tone.WARN)
