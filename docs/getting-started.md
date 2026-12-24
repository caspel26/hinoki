---
status: implemented
related:
  - quick-start.md
  - cli.md
---

# Installation

Hinoki installs from PyPI as `hinoki-api`. You need Python 3.12 or newer and
[uv](https://docs.astral.sh/uv/) 0.9 or newer. Release wheels exist for Linux
(x86_64 and aarch64) and macOS (arm64 and x86_64); no Rust toolchain is needed
for them. There is no Windows wheel: on Windows, use
[WSL](https://learn.microsoft.com/windows/wsl/).

## Install from PyPI

```sh
uv tool install hinoki-api
hinoki version
```

`uv tool install` puts the `hinoki` command on your `PATH`. To add Hinoki to an
existing project instead, run `uv add hinoki-api` (`uv add 'hinoki-api[granian]'`
also installs Granian). If `uv` does not pick a release candidate, add
`--prerelease allow`.

The `hinoki` name on PyPI belongs to an unrelated legacy package: install
`hinoki-api`, never `hinoki`.

## Install from source

To work on Hinoki itself, or on a platform without a wheel, build from a
checkout. This needs a stable Rust toolchain from
[rustup](https://rustup.rs/).

```sh
git clone https://github.com/caspel26/hinoki
cd hinoki
uv sync --locked
uv run hinoki version
```

`uv sync --locked` builds the Rust extension and installs the development tools.
The last command confirms the installation:

```text
hinoki 0.1.0-rc.2
```

Next: the [Quick start](quick-start.md) creates and serves a project.
