# Deploy with Docker

Run a project made by `hinoki new` in containers: one Compose file to develop
with reload, one for production. The examples use a project called `shop` with
PostgreSQL (`hinoki new shop --database postgresql`); replace `shop` and the
`SHOP_` prefix with yours.

## Before you start

- Commit `uv.lock` (`uv lock`): the images install exactly what it pins.
- Use a Debian-based image such as `python:3.13-slim`. Hinoki publishes Linux
  wheels for glibc on x86_64 and aarch64, so the build needs no Rust toolchain.
  There is no musl wheel: on Alpine the install compiles from source.
- A release candidate must be pinned exactly in `pyproject.toml`
  (`"hinoki-api[granian]==0.1.0rc3"`).

## Dockerfile

One file builds both images. `dev` keeps the development tools and `prod` holds
only the runtime dependencies and your code, and runs as an unprivileged user.

```dockerfile
# syntax=docker/dockerfile:1
FROM python:3.13-slim AS base
ENV UV_PROJECT_ENVIRONMENT=/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 PATH=/venv/bin:$PATH
WORKDIR /app

FROM base AS deps
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
COPY pyproject.toml uv.lock ./

# Development: every dependency group; compose mounts the source over /app.
FROM deps AS dev
RUN uv sync --locked --no-install-project
CMD ["hinoki", "dev", "--host", "0.0.0.0"]

FROM deps AS build
RUN uv sync --locked --no-install-project --no-dev --compile-bytecode

# Production: no uv, no development dependencies, not root.
FROM base AS prod
RUN useradd --system --uid 10001 app
COPY --from=build /venv /venv
COPY . .
USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["hinoki", "serve", "--host", "0.0.0.0"]
```

The environment lives in `/venv`, outside `/app`, so mounting your source over
`/app` does not hide it. Keep local files and secrets out of the image with a
`.dockerignore`:

```text
.git/
.venv/
.env
.env.*
.hinoki/
**/__pycache__/
.mypy_cache/
.pytest_cache/
.ruff_cache/
```

## Development

```yaml
# Development: `docker compose up --build`
services:
  db:
    image: postgres:17
    environment:
      POSTGRES_DB: shop
      POSTGRES_USER: shop
      POSTGRES_PASSWORD: shop  # local development only
    volumes:
      - db:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "shop", "-d", "shop"]
      interval: 2s
      retries: 30

  web:
    build:
      context: .
      target: dev
    environment:
      SHOP_DATABASE__URL: postgresql://shop:shop@db:5432/shop?sslmode=disable
    volumes:
      - .:/app
    ports:
      - "127.0.0.1:8000:8000"
    depends_on:
      db:
        condition: service_healthy

volumes:
  db:
```

```sh
docker compose up --build
```

`hinoki dev` reloads when you edit a file in the mounted directory. Run the other
commands inside the running container:

```sh
docker compose exec web hinoki migrations plan items
docker compose exec web hinoki migrations apply
docker compose exec web pytest
```

The files `migrations plan` writes appear in your checkout; commit them. On Linux
the container runs as root, so they are owned by root there. After you change
dependencies, run `uv lock` and `docker compose up --build` again.

## Production

```yaml
# Production: `docker compose -f compose.prod.yaml up --build -d`
x-app: &app
  image: shop:prod
  build:
    context: .
    target: prod
  environment:
    SHOP_DATABASE__URL: postgresql://shop:${POSTGRES_PASSWORD:?}@db:5432/shop?sslmode=disable
    # 127.0.0.1 is the Host the container health check sends.
    SHOP_ALLOWED_HOSTS: ${APP_HOST:?},127.0.0.1
    SHOP_DOCS__DOCS_URL: ""

services:
  db:
    image: postgres:17
    environment:
      POSTGRES_DB: shop
      POSTGRES_USER: shop
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?}
    volumes:
      - db:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "shop", "-d", "shop"]
      interval: 2s
      retries: 30
    restart: unless-stopped

  # Runs once per deployment, before the application starts.
  migrate:
    <<: *app
    command: ["hinoki", "migrations", "apply"]
    depends_on:
      db:
        condition: service_healthy

  web:
    <<: *app
    ports:
      - "127.0.0.1:8000:8000"  # put your TLS proxy in front
    depends_on:
      migrate:
        condition: service_completed_successfully
    stop_grace_period: 40s
    restart: unless-stopped

volumes:
  db:
```

```sh
export APP_HOST=app.example.com
export POSTGRES_PASSWORD='a long random value'
docker compose -f compose.prod.yaml up --build -d
```

Compose refuses to start when either variable is missing. Use a password without
characters that are special in a URL, or percent-encode it in
`SHOP_DATABASE__URL`.

What the file does:

- **Migrations run once.** `migrate` applies them and exits, and `web` starts only
  if it succeeded. Never apply them from the application's startup: every worker
  and replica would run them. See [migrations](https://hinoki.caspel.dev/dev/migrations.md).
- **Hosts are named.** `SHOP_ALLOWED_HOSTS` lists the public name, plus
  `127.0.0.1` for the health check. Other `Host` headers receive `400`.
- **The docs page is off.** The OpenAPI document at `/openapi.json` is still
  served; set `SHOP_DOCS__OPENAPI_URL` to an empty value to turn it off too.
- **Shutdown is graceful.** `docker stop` sends `SIGTERM`, and running requests
  get `lifecycle.shutdown_timeout` (10 seconds by default) to finish.
  `stop_grace_period` must be longer than that timeout.

### Post-quantum key exchange

Every TLS connection Hinoki accepts or opens (the Kiso server, PostgreSQL,
MySQL, MariaDB, Redis, outbound HTTP and mail) supports the hybrid key exchange
`X25519MLKEM768`, which keeps traffic recorded today from being decrypted later
by a quantum computer. There is nothing to configure.

* Outgoing connections ask for it first. A server without it negotiates a
  classic group.
* The Kiso server follows the client's order of preference: a client that lists
  the hybrid group after a classic one gets the classic one. Current browsers
  and OpenSSL 3.5 list it first.
* An outgoing connection to a TLS 1.3 server that accepts only `secp384r1`
  (without the hybrid group) now takes one more round trip to open.

This covers the key exchange only: certificates and signatures, including JWTs,
use the same algorithms as before. A proxy that terminates TLS in front of
Hinoki decides for its own connections, and `--server granian` uses Granian's
TLS. The first TLS message is about 1.2 KB larger, which a very old middlebox
may mishandle.

### TLS and the reverse proxy

The port is published on `127.0.0.1` only. Put a proxy that terminates TLS in
front of it, and list the address the application sees it connect from in
`SHOP_SERVER__TRUSTED_PROXIES`, so that Hinoki believes its forwarded headers.
See [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md#reverse-proxies-and-request-ids).

### Database

`sslmode=disable` is right only for a database on the private Compose network.
For a managed or remote server, use `sslmode=verify-full`.

### Workers and replicas

Set `SHOP_SERVER__WORKERS` to use more cores. Each worker has its own database
pool, so the server receives up to `replicas × workers × max_size` connections
(`max_size` is 10 by default). See [settings](https://hinoki.caspel.dev/dev/settings.md).

### Health check

The `HEALTHCHECK` calls the `/health` action that `hinoki new` generates. It only
shows that a worker answers, not that the database is reachable. For Kubernetes,
see the [startup probe](https://hinoki.caspel.dev/dev/serving.md#optional-startup-probe).

## Errors and edge cases

- `uv sync --locked` fails in the build: `uv.lock` is missing or out of date; run
  `uv lock` and build again.
- The container is `unhealthy` but answers from outside: `SHOP_ALLOWED_HOSTS`
  does not list `127.0.0.1`.
- The port is unreachable: the server listens on `127.0.0.1` inside the
  container unless started with `--host 0.0.0.0` (or `SHOP_SERVER__HOST`).

## See also

- [Serve an application](https://hinoki.caspel.dev/dev/serving.md)
- [Kiso server](https://hinoki.caspel.dev/dev/kiso.md)
- [Settings](https://hinoki.caspel.dev/dev/settings.md#built-in-fields-and-defaults)
