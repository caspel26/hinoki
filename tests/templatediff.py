"""Differential test of the page template scanner against html5lib.

Not collected by the default run (it needs html5lib and cargo); run it with

    uv run --locked --with html5lib pytest tests/templatediff.py

Two seeded corpora:

- Literal html cut at a random point. ``HtmlScanner::page()`` (through the
  ``scancontext`` example of ``crates/template``) classifies the point as
  text, comment, a quoted value of a named attribute, or refused; html5lib
  parses the html with a sentinel at the point, and the sentinel's place in
  the tree is compared with the scanner's answer.
- Page templates built from a grammar (tags, attributes, quotes, comments,
  ``if``/``for``/``use``/``section``) compiled through ``core.PageTemplate``.
  Each accepted template is rendered with benign and with hostile values;
  html5lib must read the same elements and attribute names from both, and
  each placeholder's sentinel must land where the template put it.

Every finding is printed; ``-s`` shows them, and the test fails on any
mismatch where the scanner accepts a place that html5lib reads differently.
"""

from __future__ import annotations

import dataclasses
import datetime
import random
import subprocess
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import core
from hinoki.ui.templates import Raw, TemplateError

html5lib = pytest.importorskip("html5lib")

ROOT = Path(__file__).resolve().parent.parent
SEED = 20260517
CASES = 2000
SENTINEL = "zqzsentinelzqz"
HOSTILE = "\"'><b x=1>&amp;<!--</script>--><svg onload=x>javascript:alert(1)"
# Elements whose content no escaping makes safe, in any namespace.
RAW = {
    "script", "style", "xmp", "iframe", "noembed", "noframes", "noscript", "plaintext",
}  # fmt: skip


def seeded(offset: int = 0) -> random.Random:
    return random.Random(SEED + offset)  # noqa: S311 - a reproducible corpus, not a secret


# -- where html5lib puts a sentinel --------------------------------------------


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def places(document: Any, needle: str) -> set[str]:
    """Every place of ``needle`` in an html5lib etree: ``text``, ``raw``,
    ``comment``, ``attr <name>`` or ``name``; ``dropped`` when it is gone."""
    found: set[str] = set()
    for element, parent in walk(document, None):
        found |= element_places(element, needle)
        if needle in (element.tail or ""):
            found.add(text_place(parent))
    return found or {"dropped"}


def element_places(element: Any, needle: str) -> set[str]:
    """Where ``needle`` sits in one node, its tail aside."""
    if not isinstance(element.tag, str):  # a comment, a doctype or a processing node
        return {"comment"} if needle in (element.text or "") else set()
    found = {"name"} if needle in element.tag else set()
    for key, value in element.attrib.items():
        name = local(key if isinstance(key, str) else ":".join(key))
        if needle in name:
            found.add("name")
        if needle in value:
            found.add(f"attr {name.lower()}")
    if needle in (element.text or ""):
        found.add(text_place(element))
    return found


def text_place(parent: Any) -> str:
    if parent is not None and isinstance(parent.tag, str) and local(parent.tag) in RAW:
        return "raw"
    return "text"


def walk(element: Any, parent: Any) -> Iterator[tuple[Any, Any]]:
    yield element, parent
    for child in element:
        yield from walk(child, element)


def parse(html: str) -> Any:
    """The html as a body's content, where templates are placed; a comment
    before the ``<html>`` start tag would be outside the etree root."""
    return html5lib.parse(
        "<!doctype html><html><body>" + html,
        treebuilder="etree",
        namespaceHTMLElements=False,
    )


def shape(html: str) -> list[tuple[int, str, tuple[str, ...]]]:
    """The elements and their attribute names, in document order."""
    rows = []

    def visit(element: Any, depth: int) -> None:
        if isinstance(element.tag, str):
            names = tuple(sorted(str(key) for key in element.attrib))
            rows.append((depth, element.tag, names))
        for child in element:
            visit(child, depth + 1)

    visit(parse(html), 0)
    return rows


# -- corpus 1: literal html and the scanner's classification -------------------

TAGS = [
    "div", "a", "p", "span", "b", "title", "textarea", "script", "style",
    "svg", "math", "select", "noscript", "iframe", "xmp", "template", "table",
    "td", "img", "form", "option", "foreignObject", "desc", "mi", "annotation-xml",
]  # fmt: skip
ATTRS = [
    "class", "title", "href", "src", "onclick", "style", "data-x", "value",
    "xlink:href", "alt", "action", "formaction", "srcdoc", "on", "hrefx",
]  # fmt: skip
WORDS = ["x", "a b", "&amp;", "&lt", "1>2", "--", "-->", "?", "/", "=", "'", '"']
MARKUP = [
    "<!-- c -->", "<!--", "-->", "<!-->", "<!--->", "--!>", "<!--x--!>",
    "<![CDATA[ x ]]>", "<![CDATA[", "]]>", "<!doctype html>", "<!x>", "<?x>",
    "</", "<", ">", "&", "</p>", "</script>", "</style>", "</title>", "<br/>",
    "</div x=\"1\">", "<a/b>", "<a\tb>", "\n", "<!--[if IE]>", "<![endif]-->",
]  # fmt: skip


ATTRIBUTE_LAYOUTS = [' {}="{}"', " {}='{}'", " {}={}", " {}", ' {} = "{}"']


def attribute(rng: random.Random) -> str:
    value = rng.choice(WORDS)
    layout = rng.choice(ATTRIBUTE_LAYOUTS)
    if layout == " {}={}":  # an unquoted value ends at a blank
        value = value.replace(" ", "")
    return layout.format(rng.choice(ATTRS), value)


def piece(rng: random.Random) -> str:
    match rng.randrange(6):
        case 0 | 1:
            tag = rng.choice(TAGS)
            attrs = "".join(attribute(rng) for _ in range(rng.randrange(3)))
            return f"<{tag}{attrs}{rng.choice(['>', '/>', ' >'])}"
        case 2:
            return f"</{rng.choice(TAGS)}>"
        case 3:
            return rng.choice(MARKUP)
        case _:
            return rng.choice(WORDS)


def literal_cases(rng: random.Random, count: int) -> list[tuple[str, str]]:
    """Half cut anywhere, half between two pieces or inside a quoted value,
    where a template can place a value."""
    cases = []
    for _ in range(count):
        pieces = [piece(rng) for _ in range(rng.randrange(1, 9))]
        html = "".join(pieces)
        if rng.random() < 0.5:
            cut = rng.randrange(len(html) + 1)
        else:
            at = rng.randrange(len(pieces) + 1)
            cut = len("".join(pieces[:at]))
            quote = html.find('="', cut)
            if quote >= 0 and rng.random() < 0.5:
                cut = quote + 2
        cases.append((html[:cut], html[cut:]))
    return cases


def scanner_places(prefixes: list[str]) -> list[str]:
    """The scanner's answer for each prefix, from the ``scancontext`` example."""
    lines = "".join(prefix.encode().hex() + "\n" for prefix in prefixes)
    done = subprocess.run(
        ["cargo", "run", "-q", "-p", "hinoki-template", "--example", "scancontext"],  # noqa: S607
        input=lines,
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


def compare(scanner: str, html5: set[str]) -> str:
    """``same``, ``refused`` (the scanner refuses a place html5lib reads as
    safe or not), ``dropped`` (html5lib discards the value) or ``mismatch``."""
    if scanner == "refused":
        return "refused"
    if html5 == {"dropped"}:
        return "dropped"
    return "same" if html5 == {scanner} else "mismatch"


def test_the_scanner_classifies_places_as_html5lib_does() -> None:
    cases = literal_cases(seeded(), CASES)
    answers = scanner_places([prefix for prefix, _ in cases])
    assert len(answers) == len(cases)
    tally: Counter[str] = Counter()
    refused: Counter[str] = Counter()
    mismatches = []
    for (prefix, suffix), scanner in zip(cases, answers, strict=True):
        html5 = places(parse(prefix + SENTINEL + suffix), SENTINEL)
        verdict = compare(scanner, html5)
        tally[verdict] += 1
        if verdict == "refused":
            refused[" ".join(sorted(html5))] += 1
        if verdict == "mismatch":
            mismatches.append((prefix, suffix, scanner, sorted(html5)))
    print(f"\ncontext corpus: {len(cases)} cases, seed {SEED}: {dict(tally)}")
    print(f"refused by the scanner, as html5lib reads them: {dict(refused)}")
    for prefix, suffix, scanner, read in mismatches:
        print(f"MISMATCH scanner={scanner} html5lib={read} {prefix!r} | {suffix!r}")
    assert mismatches == []


# -- corpus 2: page templates rendered with benign and hostile values ----------


@dataclasses.dataclass
class Draft:
    """A template being generated: its source and the place each placeholder
    was put (``text`` or ``attr <name>``)."""

    rng: random.Random
    parts: list[str] = dataclasses.field(default_factory=list)
    slots: dict[str, str] = dataclasses.field(default_factory=dict)
    depth: int = 0

    def slot(self, place: str) -> str:
        name = f"v{len(self.slots)}"
        self.slots[name] = place
        return name


SAFE_TAGS = ["div", "p", "span", "b", "em", "section", "ul", "li", "td", "table"]
VALUE_ATTRS = ["class", "title", "href", "data-x", "alt", "aria-label", "src"]


def element(draft: Draft) -> str:
    rng = draft.rng
    tag = rng.choice(SAFE_TAGS)
    attrs = ""
    for _ in range(rng.randrange(3)):
        name = rng.choice(VALUE_ATTRS)
        if name in attrs:
            continue
        quote = rng.choice(['"', "'"])
        literal = rng.choice(["", "x ", "/p?q=1&amp;r=2 "])
        if rng.random() < 0.6:
            value = f"{literal}{{{{ {draft.slot(f'attr {name}')} }}}}"
        else:
            value = literal
        attrs += f" {name}={quote}{value}{quote}"
        if rng.random() < 0.2:
            attrs += "{% if flag %} hidden{% endif %}"
    return f"<{tag}{attrs}>{body(draft)}</{tag}>"


def text_slot(draft: Draft) -> str:
    return f"{{{{ {draft.slot('text')} }}}}"


def branch(draft: Draft) -> str:
    return f"{{% if flag %}}{body(draft)}{{% else %}}{body(draft)}{{% endif %}}"


def loop(draft: Draft) -> str:
    each = "<i>{{ item.name }}</i>"
    return f"{{% for item in items %}}{each}{body(draft)}{{% endfor %}}"


def boxed(draft: Draft) -> str:
    return f"{{% use Box %}}{body(draft)}{{% enduse %}}"


def card(draft: Draft) -> str:
    footer = f"{{% section footer %}}{body(draft)}{{% endsection %}}"
    return f"{{% use Card %}}{body(draft)}{footer}{{% enduse %}}"


def literal(draft: Draft) -> str:
    if draft.rng.random() < 0.15:
        return risky(draft)
    return draft.rng.choice(["<!-- note -->", "plain", "a &lt; b", "<hr>"])


NODES = [element, element, text_slot, branch, loop, boxed, card, literal, literal]


def node(draft: Draft) -> str:
    if draft.depth > 3:
        return draft.rng.choice(["text", "&amp;", "<br>"])
    draft.depth += 1
    try:
        return draft.rng.choice(NODES)(draft)
    finally:
        draft.depth -= 1


RISKY = [
    ("<!-- {} -->", "comment"),
    ("<textarea>{}</textarea>", "text"),
    ("<title>{}</title>", "text"),
    ("<script>{}</script>", "raw"),
    ("<style>{}</style>", "raw"),
    ("<svg><style>{}</style></svg>", "raw"),
    ("<svg><desc>{}</desc></svg>", "text"),
    ("<math><mi>{}</mi></math>", "text"),
    ("<p title={}>x</p>", "attr title"),
    ('<p onclick="{}">x</p>', "attr onclick"),
    ('<p style="{}">x</p>', "attr style"),
    ("<p {}>x</p>", "name"),
    ("<{}>x", "name"),
    ('<noscript><p title="{}"></noscript>', "raw"),
    ('<select><option value="{}">x</option></select>', "attr value"),
]


def risky(draft: Draft) -> str:
    """A placement the scanner may refuse; one it accepts is still checked."""
    layout, place = draft.rng.choice(RISKY)
    return layout.format(f"{{{{ {draft.slot(place)} }}}}")


def body(draft: Draft) -> str:
    return "".join(node(draft) for _ in range(draft.rng.randrange(1, 4)))


LIBRARY = [
    ("Box", "components/Box.html", '<div class="box">{{ children }}</div>'),
    (
        "Card",
        "components/Card.html",
        '<article class="card">{{ children }}'
        "{% if footer %}<footer>{{ footer }}</footer>{% endif %}</article>",
    ),
]


def compile_template(source: str) -> core.PageTemplate:
    files = [*LIBRARY, ("T", "components/T.html", source)]
    return core.PageTemplate([("app", "component", files)])


def render(page: core.PageTemplate, slots: dict[str, str], value: object) -> str:
    values: dict[str, object] = {
        name: (value(name) if callable(value) else value) for name in slots
    }
    values["flag"] = True
    values["items"] = [{"name": value("item") if callable(value) else value}] * 2
    read = {name for name, _ in page.parameters("T")}
    given = {name: each for name, each in values.items() if name in read}
    rendered, _ = page.render("T", given, Raw, datetime.UTC)
    return rendered


def template_cases(rng: random.Random, count: int) -> Iterator[Draft]:
    for _ in range(count):
        draft = Draft(rng)
        draft.parts.append(body(draft))
        yield draft


def check_rendered(draft: Draft) -> list[str]:
    """What html5lib reads differently from what the template meant."""
    source = "".join(draft.parts)
    try:
        page = compile_template(source)
    except TemplateError:
        return ["refused"]
    problems = []
    if shape(render(page, draft.slots, "benign")) != shape(
        render(page, draft.slots, HOSTILE)
    ):
        problems.append("tree")
    marked = parse(render(page, draft.slots, lambda name: f"{SENTINEL}{name}x"))
    for name, place in draft.slots.items():
        found = places(marked, f"{SENTINEL}{name}x")
        if found not in ({place}, {"dropped"}):
            problems.append(f"{name}: meant {place}, html5lib {sorted(found)}")
    return problems


def test_each_risky_placement_is_refused_or_lands_where_meant() -> None:
    verdicts = {}
    for layout, place in RISKY:
        draft = Draft(seeded())
        draft.parts.append(layout.format(f"{{{{ {draft.slot(place)} }}}}"))
        problems = check_rendered(draft)
        verdicts[layout] = "refused" if problems == ["refused"] else problems or "ok"
    print()
    for layout, verdict in verdicts.items():
        print(f"risky {layout!r}: {verdict}")
    assert all(verdict in ("refused", "ok") for verdict in verdicts.values())


def test_rendered_templates_keep_their_tree_and_places() -> None:
    tally: Counter[str] = Counter()
    failures = []
    for draft in template_cases(seeded(), CASES):
        problems = check_rendered(draft)
        tally["refused" if problems == ["refused"] else "checked"] += 1
        if problems and problems != ["refused"]:
            failures.append(("".join(draft.parts), problems))
    tally["mismatch"] = len(failures)
    print(f"\ntemplate corpus: {CASES} templates, seed {SEED}: {dict(tally)}")
    for source, problems in failures:
        print(f"MISMATCH {problems} {source!r}")
    assert failures == []
