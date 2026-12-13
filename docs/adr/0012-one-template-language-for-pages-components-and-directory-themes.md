# ADR 0012 — One template language for pages, components and directory themes

Status: Proposed · 2026-12-12. Supersedes decision 2 of [ADR 0011](0011-ui-pages-and-static-files.md) (see "What this supersedes").

**Context.** HTML pages are rendered by two template engines that have no logic: `core.AdminTemplate` for the admin's built-in components and `core.UiTemplate` for `ui.Component`; a third engine, in the mail crate, renders email ([ADR 0007](0007-email-templates.md)). A theme is a Python `Theme` dataclass that holds tokens, two layout switches and appended CSS, so markup can only be changed by overriding admin component files one at a time. Those overrides are checked much less strictly than components (a `<script>`, an `on*` attribute or a missing override directory is accepted silently), most errors carry no file, line or suggestion, `Admin(...)` reads every template at import, much of the admin's markup is built in Python f-strings that no template can reach, and `ui` pages cannot be given overrides at all.

**Decision.**

1. **One page template language, in the `{% %}` family of the mail engine.** One lexer and parser in one pure-Rust crate with two dialects. Mail keeps its dialect unchanged. Both dialects share one HTML scanner, one control-flow rule, one URL rule and one error model. The page language has `{{ value }}`, `{% if %}`/`{% elif %}`/`{% else %}`, `{% for %}`/`{% empty %}`, `{# comment #}` and components. Components are the only reuse mechanism: `{% use Badge tone="ok" /%}` and `{% use Panel %}…{% section footer %}…{% endsection %}{% enduse %}` replace includes, layouts and blocks, and `{% use parent %}` invokes the version of a component below an override. Every `use` names its component literally, so the composed tree of each page is built and checked once, when a worker starts.
2. **A component is a template file; a Python class is optional.** `components/Name.html` is a component whose parameters are inferred from the template and checked at every call site at startup. A `ui.Component` class of the same name, when written, is a `Schema` (keyword-only, validated when built, typed for mypy and IDEs) and supplies types. Classes decorated with `@dataclasses.dataclass(frozen=True)` keep working on a legacy path. Python reaches components with `ui.use("Name", ...)`.
3. **Themes are data directories.** A theme is `theme.toml`, tokens, CSS, allowlisted assets and component templates. It is loaded by path or from the `hinoki.themes` entry point, and applies to the admin and to ui pages. It may extend a built-in theme or start from nothing (`extends = "none"`). The built-in markup and its `hn-*` classes are a documented, versioned contract (`contract = 1`).
4. **The numbered decisions O1 to O18** below, taken by the owner on 2026-12-12 or delegated by the owner "for the best usability".

| # | Decision |
| --- | --- |
| O1 | `{{ x }}` places a block value as well as text. The kind is decided by type, and a block is allowed only in text. There is no separate raw marker in the new syntax. |
| O2 | Cases that are silent today fail at startup: overrides that hold `<script>` (except the legacy `admin.js` line), `on*`, `style=` or `<meta http-equiv>`; stray template syntax; the four in-tag names that are removed (`current` on navitem and tab, `open` on fieldset, `enctype` on form); a link; and a missing override directory. |
| O3 | The mail HTML context check ignored control flow; that defect is fixed on this branch, and its rule is adopted for every dialect. |
| O4 | Themes ship no script of any kind. Their assets are limited to an extension allowlist. |
| O5 | One `[ui] theme` setting is the default for admin and ui pages; `[admin] theme` is the admin-specific default. |
| O6 | Theme packages are data only. They are located with `find_spec` and never imported, and a theme named like a built-in is an error. |
| O7 | `if` tests truthiness, with `not`, `elif` and `else`. There are no comparisons. |
| O8 | Browser auto-refresh in `hinoki dev` is left for later. |
| O9 | `hinoki theme new NAME [--from THEME \| --blank]` scaffolds a theme. |
| O10 | Contract versioning: `contract = 1`. |
| O11 | Themes ship before form controls move into templates. |
| O12 | `per_page` is bounded to 1–500 for `Admin` and `ModelAdmin`. |
| O13 | A component sees only what it is passed, and the innermost loop variable wins. |
| O14 | Syntax: the `{% %}` family for now, with the surface syntax still open to change (below). HTML-attribute directives are rejected. Components are the only reuse mechanism, invoked as `{% use X %}…{% enduse %}`. |
| O15 | A Python class is optional. A template file is a component with inferred parameters, used through `{% use %}` and `ui.use(...)`. A `ui.Component` class, when written, is a `Schema`. |
| O16 | Themes can be built from scratch (`extends = "none"`). |
| O17 | The work is delivered as one pull request of scoped commits. |
| O18 | `Schema`-style components are keyword-only, which is what mypy accepts. Legacy decorated components keep working positionally at runtime. The self-closing marker `/%}` stays. `abc.ABC` mixed into a component is a loud error. |

**What this supersedes.** Decision 2 of ADR 0011 is superseded in these parts:

- "`ui.Component` is a dataclass with a `template` in the admin's placeholder syntax": a component is a template file or a `Schema` class, in the syntax above.
- "Field types are limited to scalars and slots of `ui.Block`, so a template has no logic": templates now have `if` and `for`, and fields may be records and lists.
- The engine, `crates/bindings/src/uitemplate.rs`, which the new engine replaces.

These parts of decision 2 stay: the strict HTML scanner and the list of refused placements, the render-time check that replaces an unsafe URL by `about:invalid` with a warning that never names the value, loading once per class and process and never at import, and the registration and discovery rules. Decisions 1 and 3 of ADR 0011 are unchanged.

**Syntax may still change.** The owner chose the `{% %}` family with "for now I lean to Jinja and Django, but let's keep exploring". The surface syntax lives only in the page dialect's lexer. The parser, the checks, the error model and the renderer do not depend on its spelling, so the spelling can change until this ADR is accepted, at the cost of the lexer module, the documentation and the test fixtures. The alternatives that were compared (words with `{end}`, sigils, HTML attributes; classic `include`/`extends`/`block`) are in the design's Appendix A.

**Consequences.**

- The old placeholder syntax `{{{ x }}}` is read only through a legacy reader for old override file names and inline component templates that use no new tag; in new-syntax files it is an error. Overrides with the silent cases of O2, and the four removed in-tag names, stop startup with a positioned message.
- `Admin(...)` stores what it is given and reads no file; templates and themes are read when a worker starts (`Hinoki.prepare()`) and by `hinoki check`.
- Positional construction of an undecorated `ui.Component` fails at runtime and under mypy. A wrong field type fails with `ValidationError` when the component is built, instead of `TemplateError` at render.
- A `Schema` that holds `ui.Block` fields is Python-only: it is refused as a request or response type, in OpenAPI and in MCP.
- The built-in themes and their tokens stay Python constants, so reading `admin.THEMES` touches no file. Built-in output is kept byte-identical by golden snapshots while the markup moves into components.
- The markup of the built-in components (its `hn-*` classes, structure, ARIA attributes and `data-hn-*` hooks) becomes public contract 1; renaming or removing one bumps the contract.
- Limits are constants, not settings: a 64 MiB output cap per page, 1,000,000 expanded nodes per composed tree, a nesting depth of 16, and a budget of 100,000 repeated iterations per render.
- `hinoki dev` restarts the worker on template, CSS and theme changes; there is no hot swap.

**Alternatives.** Jinja2 or MiniJinja as a dependency (rejected: expression languages with filters and calls, auto-escaping that is not context-aware, and a third escaping model); classic `include`, `extends` and `block` (rejected: three mechanisms instead of one component form, with an implicit scope); a required `{% params %}` declaration on template-only components (rejected: ceremony, since inference plus call-site checks give the same startup safety for names); an auto-dataclass or a lazy metaclass for components (rejected in favour of `Schema`); a fixed iteration cap (rejected: it would turn a large legitimate list into a `500`); hot-swapping templates in a running worker (rejected: it needs locks and invalidation, and the restart already exists).

**Revisit when** the surface syntax is reviewed for acceptance, form controls move into components (O11), browser auto-refresh in `hinoki dev` is wanted (O8), or an application needs a limit that these constants do not allow.
