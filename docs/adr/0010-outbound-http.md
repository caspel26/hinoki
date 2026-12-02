# ADR 0010: Pure-Rust Outbound HTTP Client

## Status

Accepted.

## Context

Applications built with Hinoki frequently call downstream HTTP services (OAuth
providers, webhooks, internal microservices). Relying on `httpx` or `aiohttp`
would violate Hinoki's zero-Python-runtime-dependency boundary
(`pyproject.toml` `dependencies = []`), while leaving every app to hand-roll
timeouts, connection limits, redirect header stripping, and secret redaction
invites production outages and credential leaks.

## Decision

Implement the outbound HTTP/1.1 client in a dedicated pure-Rust workspace crate
(`crates/outbound`, exposed via `crates/bindings` and `python/hinoki/outbound.py`):

1. **Transport**: `hyper` (`client` + `http1`) over `tokio` TCP and
   `tokio-rustls` + `webpki-roots` for HTTPS.
2. **Bounded resources**: Per-origin semaphore-bounded connection pool
   (`max_per_origin`, default `16`), mandatory connect/read/total timeouts,
   streaming `max_response_bytes` limit (`16 MiB` default), and full-jitter
   exponential backoff retries limited to idempotent methods by default.
3. **Security defaults**: `follow_redirects=False` by default; cross-origin
   redirects strip `Authorization`, `Proxy-Authorization`, `Cookie`, and
   `Set-Cookie`;
   URLs with embedded userinfo are rejected; query strings and sensitive headers
   are redacted in errors and logs.
4. **Testing & sync twins**: `ClientModule.fake(routes=..., app=...)` supports
   static/dynamic stubs and in-memory ASGI app dispatch, and `Client` exposes
   `a`-prefixed async methods alongside unprefixed blocking twins.

## Consequences

- `Cargo.toml` / `Cargo.lock` add `hyper`, `hyper-util`, `http`, and
  `http-body-util` while `pyproject.toml` `dependencies = []` remains empty.
- HTTP/2 and SOCKS proxies are out of scope for `0.1.x`.
