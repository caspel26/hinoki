# Release checklist

How a Hinoki release is prepared. Nothing here runs by itself: the release
build workflow produces files, and publishing them is a manual decision of the
owner.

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
   (`workspace.package.version`), then run `uv lock` so `uv.lock` follows. The
   docsite footer reads `project.version` when the site is built, so there is
   no third place to edit.
4. Apply the [compatibility policy](https://hinoki.caspel.dev/dev/status.md): a `0.1.z` patch keeps documented
   contracts and `0.1.0` migration files compatible. A breaking pre-1.0 change
   requires a later `0.y.0`, release notes and an upgrade path for migration
   state if version 1 will no longer be read.
5. In `CHANGELOG.md`, turn `Unreleased` into `[X.Y.Z] - date`. For the first
   release, also reword its Summary sentence and the intro of
   [Changelog](https://hinoki.caspel.dev/dev/changelog.md), and drop the rule on fix entries from `CLAUDE.md`,
   `CONTRIBUTING.md` and the pull request template.
6. Update [Status](https://hinoki.caspel.dev/dev/status.md) and the `Pre-alpha, not released` notes in the
   README if they no longer hold.
7. Merge these changes by pull request.

## Build and inspect the artifacts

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

The repository has no automated publishing and no PyPI credentials. Publishing
is the owner's action:

1. Upload `dist/*/*` to PyPI by the owner's chosen method (a project token or
   trusted publishing configured for this repository).
2. Install the published version in a clean environment and run
   `python scripts/smoke_wheel.py` with that environment's interpreter.
3. Tag the release `vX.Y.Z`. The tag must equal `project.version`: the
   `release` job of `deploy-docs.yml` checks it and publishes the versioned
   documentation (see [Documentation versions](https://hinoki.caspel.dev/dev/documentation-versions.md)).
   The development documentation must be published first.

## Signed release assets

`.github/workflows/sign-release.yml` attaches a keyless Sigstore bundle,
`<asset>.sigstore.json`, to every asset of a release when it is published. For a
release that already exists, run it by hand:

```sh
gh workflow run sign-release.yml -f tag=TAG
```

It skips assets that already have a bundle and never replaces one. Verify a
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
