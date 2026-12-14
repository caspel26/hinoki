---
status: implemented
related:
  - cli.md
  - parity.md
  - import-openapi.md
---

# Diff two contracts with `hinoki diff-contract`

`hinoki diff-contract` compares the OpenAPI documents of two APIs and exits nonzero when they differ in a way nobody approved. It is for porting an API or refactoring one: the document comparison needs no running server, and `--sample` adds the answers of the two live apps. [`hinoki parity`](parity.md) stays the tool for a hand-written request catalogue; this command is the quick check built from the documents.

```sh
hinoki diff-contract http://127.0.0.1:8000 http://127.0.0.1:8100 \
       --sample --allowlist diff-allow.toml --report diff.json
hinoki diff-contract openapi-old.json myproject.app:app --key-order
```

Each side is an OpenAPI JSON file (YAML is refused), the base URL of a running app (`/openapi.json` is fetched; a URL ending in `.json` is fetched as given) or a `module:app` target, built without serving it as in [`hinoki openapi`](cli.md). A URL carries no userinfo, query or fragment, and a reference is followed only inside its document.

## What is compared

| Aspect | Reported when |
| --- | --- |
| `path`, `operation` | a path or a method exists on one side only |
| `status` | a response status is declared on one side only |
| `header:NAME` | a declared response header, its type or its optionality differs; `header:content-type` covers the declared media types |
| `body` | a property of the response JSON schema is missing, or has another type, format or optionality (`string?` is optional); `anyOf` and `oneOf` compare as a type union and `allOf` is merged |
| `body-key-order` | with `--key-order`: the same properties in another order |

With `--sample`, every `GET` operation of the reference document that can be called without unknown parameters is sent to both apps through the parity runner (the cases `hinoki parity init --from-openapi` would write). Its live differences (`status`, `header:NAME`, `body`, and so on) join the report with origin `live`. When a side is not a URL, give `--ref-base` or `--cand-base`. Other methods are never sent.

## Allowlist

```toml
version = 1

[[divergence]]
id = "GAP-12"
reason = "ids are strings in the new API"
operation = "GET /pets"        # optional glob over "METHOD /path"; default "*"
aspects = ["body"]             # optional prefixes such as "header" or "header:x-rate"; default any
```

Every entry needs `id` and `reason`; unknown keys and duplicate ids are errors (exit 2). An entry that approves no difference is listed as unused and fails the run, so a fixed difference gets removed; `--allow-unused` keeps the run green.

## Output and exit codes

A table goes to standard output and `--report FILE` writes the JSON report (`differences` with status `different` or `approved`, `unused_allowlist`, `incomplete`, `totals`). `--header NAME=VALUE` (repeatable) sends the header to both apps with every live sample: `Host` for a host-based tenant, `Cookie`, a tenant header. Live values go through the parity redaction (`--redact-header` and `--redact-query` add names), and the report states URLs without credentials.

Exit `0` no unapproved difference, `1` differences or unused entries, `2` usage error, `3` a live sample failed or timed out (`--deadline` and `--concurrency` work as in parity).
