# Release checklist

How a Hinoki release is prepared. Nothing here runs by itself: the release
build workflow produces files, and publishing them happens only when the owner
publishes a GitHub release and approves the `pypi` environment.

## What a release contains

The PyPI package is named `hinoki-api`; the module you import is `hinoki`
(`pip install hinoki-api`, `import hinoki`). The `hinoki` name on PyPI belongs to
an unrelated project.

| Artifact | Platforms | Built by |
| --- | --- | --- |
| abi3 wheel (`cp312-abi3`) | Linux x86_64 and aarch64 (manylinux 2014), macOS arm64 and x86_64 | `release-build.yml` |
| Source distribution | any (needs a Rust toolchain to install) | `release-build.yml` |

Windows is not built. The native extension uses Unix sockets, so
`pip install hinoki-api` on Windows falls back to the source distribution and
stops at a compile error that points to WSL2. On Windows, install and run
Hinoki inside WSL2.

The release profile uses fat LTO with one codegen unit (`[profile.release]` in
the workspace `Cargo.toml`), which makes the release build slower than a
default one. Measure a build before relying on its duration.

## Before the release

1. Run the checks of [Toolchain and CI](https://hinoki.caspel.dev/dev/toolchain.md) on `main`, including `cargo deny check`
   and the full test suite.
2. If the change can affect speed, compare at least five current benchmark
   samples with a retained baseline (see [Benchmarks](https://hinoki.caspel.dev/dev/benchmarks.md)).
3. Set the version, which must be the same in `pyproject.toml`
   (`project.version`) and in the workspace `Cargo.toml`
   (`workspace.package.version`). All eight workspace crates
   (`crates/bindings`, `crates/orm`, `crates/kiso`, `crates/mail`,
   `crates/template`, `crates/ratelimit`, `crates/outbound`, `crates/tls`) inherit `version.workspace = true`.
   Update lockfiles and docsite metadata (`uv lock`, `cargo update --workspace`,
   `mkdocs.yml`, `theme/main.html`); `docsite/hooks.py` reads `project.version`
   from `pyproject.toml` for the footer version variable.
4. Apply the [compatibility policy](https://hinoki.caspel.dev/dev/status.md): a `0.1.z` patch keeps documented
   contracts and `0.1.0` migration files compatible. A breaking pre-1.0 change
   requires a later `0.y.0`, release notes and an upgrade path for migration
   state if version 1 will no longer be read.
5. In `CHANGELOG.md`, turn `Unreleased` into `[X.Y.Z] - date`. For the first
   release, also reword its Summary sentence and the intro of
   [Changelog](https://hinoki.caspel.dev/dev/changelog.md), and drop the rule on fix entries from `CLAUDE.md`,
   `CONTRIBUTING.md` and the pull request template.
6. Update [Status](https://hinoki.caspel.dev/dev/status.md) and the status notes in the
   README if they no longer hold.
7. Merge these changes by pull request.

### `0.1.0` version-bump plan (do not tag or publish in the bump PR)

When cutting `0.1.0`, update these files together (leaving historical
benchmark/capture snapshots such as `docs/rust-crud-orientation.md`,
`docs/getting-started.md`, and `theme/home.html` as-is unless re-recorded):

- `pyproject.toml`: set `version = "0.1.0"`.
- `Cargo.toml`: set `[workspace.package] version = "0.1.0"` (inherited by
  `crates/bindings/Cargo.toml`, `crates/orm/Cargo.toml`, `crates/kiso/Cargo.toml`,
  `crates/mail/Cargo.toml`, `crates/template/Cargo.toml`,
  `crates/ratelimit/Cargo.toml`, `crates/outbound/Cargo.toml` and `crates/tls/Cargo.toml`).
- `uv.lock`, `Cargo.lock`, and `fuzz/Cargo.lock`: refresh with the commands below.
- `mkdocs.yml` (`copyright`), `docs/status.md`, and
  `CHANGELOG.md` (`[Unreleased]` -> `[0.1.0] - YYYY-MM-DD`).

Exact refresh and verification commands (tagging `v0.1.0` and publishing to PyPI
are **not** run here; they happen only after the PR merges):

```sh
uv lock
cargo update --workspace
cargo update --manifest-path fuzz/Cargo.toml --workspace
uv lock --check
uv run --locked --group docs mkdocs build --strict
uv run --locked ruff check . && uv run --locked ruff format --check . && uv run --locked mypy
uv run --locked pytest --cov
cargo fmt --all --check && cargo clippy --workspace --all-targets -- -D warnings && cargo test --workspace
```

## Release candidate

A release candidate (`0.1.0rc1`) is cut before `0.1.0` so that the artifacts
can be installed and tried without becoming the version that people get by
default: pip ignores pre-releases unless asked (`pip install --pre hinoki-api`
or an exact pin).

Version spelling differs between the two ecosystems and both files must say the
same release:

| File | Field | Value for the first candidate |
| --- | --- | --- |
| `pyproject.toml` | `project.version` (PEP 440) | `0.1.0rc1` |
| `Cargo.toml` | `workspace.package.version` (SemVer) | `0.1.0-rc.1` |

Steps:

1. Run the checks of [Before the release](https://hinoki.caspel.dev/dev/release.md#before-the-release), steps 1 and 2,
   and set the two versions above. Refresh `uv.lock`, `Cargo.lock` and
   `fuzz/Cargo.lock` with the commands of the version-bump plan.
2. In `CHANGELOG.md`, turn `Unreleased` into `[0.1.0rc1] - date`; the final
   release renames it to `[0.1.0]`. The first release has no fix entries.
3. Build and inspect the artifacts as in
   [Build and inspect the artifacts](https://hinoki.caspel.dev/dev/release.md#build-and-inspect-the-artifacts) and check
   that the wheel file name carries `0.1.0rc1`.
4. Publish as in [Publish](https://hinoki.caspel.dev/dev/release.md#publish): create the tag `v0.1.0rc1`, publish the
   GitHub release as a pre-release and approve the `pypi` environment. Then
   install with `pip install --pre hinoki-api` and run
   `scripts/smoke_wheel.py`.
5. The documentation workflow starts only for `vX.Y.Z` tags, so a candidate
   publishes no versioned or `stable` documentation; the development
   documentation stays the reference.

Fixes found in a candidate go to `main` by pull request; the next candidate
increments the number (`0.1.0rc2`, `0.1.0-rc.2`). The final `0.1.0` follows the
[version-bump plan](https://hinoki.caspel.dev/dev/release.md#010-version-bump-plan-do-not-tag-or-publish-in-the-bump-pr).

## Build and inspect the artifacts

To dry-run a wheel locally without publishing (the CI workflow
`.github/workflows/release-build.yml` runs the same `scripts/smoke_wheel.py`
check across Python 3.12, 3.13, and 3.14):

```sh
TMP_WHEEL=$(mktemp -d "${TMPDIR:-/tmp}/hinoki-wheel-XXXXXX")
uv run --no-sync --with "maturin>=1.16.0,<2" maturin build --release --locked --out "$TMP_WHEEL/dist"
uv venv --python 3.13 "$TMP_WHEEL/venv"
uv pip install --python "$TMP_WHEEL/venv/bin/python" "$TMP_WHEEL"/dist/*.whl
"$TMP_WHEEL/venv/bin/python" scripts/smoke_wheel.py
rm -rf "$TMP_WHEEL"
```

1. Start **Release build** on `main` from the Actions tab (`workflow_dispatch`).
   A tag that starts with `v` starts the same workflow.
2. Wait for the four wheel jobs and the sdist job. Each wheel job installs the
   same wheel in clean Python 3.12, 3.13 and 3.14 environments and serves a
   minimal app with `scripts/smoke_wheel.py`. The sdist job installs the
   source archive in a clean Python 3.12 environment outside the checkout
   and runs the same smoke test.
3. Download the artifacts and check them locally:

   ```sh
   gh run download RUN_ID --dir dist
   uvx twine check dist/*/*
   ```

## Publish

`.github/workflows/publish.yml` publishes to PyPI when a GitHub release is
published. It calls `release-build.yml` (wheels, sdist and their smoke tests),
checks that the release tag is `v` plus `project.version`, and uploads the
artifacts with PyPI trusted publishing: no token is stored in the repository.

One-time setup by the owner:

1. On PyPI, add a pending publisher for the project `hinoki-api` with owner
   `caspel26`, repository `hinoki`, workflow `publish.yml` and environment
   `pypi`.
2. On GitHub, create the environment `pypi` (Settings, Environments) and add a
   required reviewer, so every upload waits for an approval.

For each release:

1. Create the tag `vX.Y.Z` (or `vX.Y.ZrcN` for a candidate) and publish the
   GitHub release from it. Mark a candidate as a pre-release. The tag must
   equal `project.version`.
2. Approve the `pypi` environment when the workflow waits for it.
3. Install the published version in a clean environment (`pip install --pre
   hinoki-api` for a candidate) and run `python scripts/smoke_wheel.py` with
   that environment's interpreter.

Pushing the tag also starts `release-build.yml` and `deploy-docs.yml` on their
own; the build then runs a second time from the release event. The `release`
job of `deploy-docs.yml` publishes versioned documentation only for `vX.Y.Z`
tags and fails its validation step for a candidate tag (see
[Release candidate](https://hinoki.caspel.dev/dev/release.md#release-candidate)).

## Signed release assets

`.github/workflows/sign-release.yml` attaches a keyless Sigstore bundle,
`<asset>.sigstore.json`, to every asset of a release when it is published. For a
release that already exists, run it by hand:

```sh
gh workflow run sign-release.yml -f tag=TAG
```

It skips assets that already have a bundle and never replaces one. A release with
no assets, such as a PyPI release whose files live on PyPI, ends with a notice
instead of a failure. Verify a
downloaded asset with [cosign](https://docs.sigstore.dev/cosign/system_config/installation/):

```sh
cosign verify-blob ASSET --bundle ASSET.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github.com/caspel26/hinoki/\.github/workflows/sign-release\.yml@refs/(heads/main|tags/.+)$'
```

A bundle proves that this repository's workflow signed those bytes when it ran.
It is not a build provenance: a benchmark archive produced elsewhere and signed
later is still produced elsewhere.

## After the release

1. Create the GitHub release from the tag, with the `CHANGELOG.md` section as
   its notes.
2. Open a pull request that adds an empty `Unreleased` section to
   `CHANGELOG.md`.
