# Hinoki public entry points review

Review date: 2026-12-01  
Reviewed revision: `d927ab5479a604a5806befbc23a8e3514f8b8ff7`  
Scope: README, docsite, project status, quickstart and benchmark report. Read-only product review; this report records findings and evidence, not product changes.

## Highest-impact follow-ups

1. Make the first-time path to a working endpoint easy to follow from README through source installation and the quickstart.
2. Keep readers oriented when they move between a task guide, API reference and section anchors.
3. Check benchmark controls and responsive behavior with keyboard and at common viewport sizes.

## Findings and evidence

| Priority | Area | Evidence and reader impact | Suggested follow-up | Verification |
| --- | --- | --- | --- | --- |
| Medium | First endpoint | The documented quickstart creates a project from a checkout. Running it in `/tmp/hinoki-review/review_notes` succeeded; Kiso returned `200 OK` and `{"status":"ok"}` from `/health`. The first run could not use port 8000 because the docsite already occupied it, so the app was served on 8001. | Preserve the source-checkout prerequisite and make the independent-project flow prominent from the README. | Repeat the documented commands in a clean temporary directory and verify `/health`. |
| Follow-up | Guide/reference orientation | Browser navigation from `/crud/` to a reference page and back succeeded. The CRUD page exposes section navigation and “On this page”. The first keyboard Tab focuses the visible “Skip to content” link. | Keep these paths discoverable; add contextual cross-links only where a guide lacks a direct reference destination. | Follow an actual API term from guide to reference and back while checking URL, hash, focus and current-page state. |
| Verified | Benchmark controls | Browser inspection found worker and request-type tablists with accessible names and selected states. Clicking “1 worker” changed the panel; `ArrowLeft` restored “8 workers”. | Preserve keyboard operation and the visible selected state. | Repeat click and arrow-key changes and confirm the associated panel and selected tab update together. |
| Verified | Responsive layout | No horizontal document overflow was found on the home page at 390×844, 768×1024 and 1440×1000. CRUD and benchmark pages also had no horizontal document overflow at those three widths in the local Playwright run. | Keep table regions independently scrollable where their content requires it; recheck after layout changes. | Compare document and viewport widths at all three sizes. |
| Not verified | 200% zoom | The available browser controls did not expose actual browser zoom. CSS `zoom` is not equivalent and was not reported as a successful zoom test. | Run a manual 200% browser zoom check for covered content, navigation and horizontal scrolling. | Repeat on guide and benchmark pages in a browser with native zoom control. |
| Not verified | Animation performance | Reduced-motion emulation was available and checked; no browser performance trace was captured. | Capture a short trace before changing animation timing or loading behavior. | Compare normal and reduced motion, layout shifts and animation activity as sections enter view. |

## Screenshots

Screenshots are local-build evidence, not screenshots of the published site.

- Home: [390 px, light](assets/home-390-light.png), [768 px, dark/reduced motion](assets/home-768-dark-reduced.png), [1440 px, dark](assets/home-1440-dark.png).
- CRUD guide: [390 px, light](assets/crud-390-light.png), [768 px](assets/crud-768.png), [1440 px](assets/crud-1440.png).
- Benchmarks: [390 px, dark/reduced motion](assets/bench-390-dark-reduce.png), [768 px](assets/benchmarks-768.png), [1440 px](assets/benchmarks-1440.png).

## Technical consistency

The strict MkDocs build passed. The source-install warning and package name (`hinoki-api`), Kiso default with Granian alternative, CRUD contracts (`RowScope`, `omit=`), admin packaging/mounting, and the Python/Rust boundary were consistent across the checked README, guides, status, roadmap and implementation sources. The benchmark report bounds its conclusions to the listed workloads, configuration and host and links retained raw artifacts. No code/documentation contradiction was confirmed in those checks.

## Commands and limits

- `uv run --locked --group docs mkdocs build --strict` — passed.
- `uv run hinoki new review_notes --dir /tmp/hinoki-review --hinoki /Users/g.casillo/Documents/hinoki --database sqlite --no-agent-files --no-mcp --no-git --install --app entries --no-input` — passed.
- `uv run hinoki dev --port 8001` in the generated project — passed; `/health` returned 200 and the expected JSON body.
- Local docsite browser checks were performed against the MkDocs preview. Published-site behavior was not checked.
- No changes were made to product source or user-facing docs as part of this review.
