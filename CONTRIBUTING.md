# Contributing

## Development environment

```bash
uv python install 3.14
uv sync --all-extras          # the dev group: test, lint and security
uv run pre-commit install
```

The dependency groups are `test` (pytest, coverage, hypothesis, mcp), `lint` (ruff,
mypy and stubs, plus `test` so the tests type check) and `security` (bandit, pip-audit).
CI installs only the group a job needs, for example
`uv sync --all-extras --no-default-groups --group test`.

## Checks

The CI pipeline runs exactly these commands. Run them before pushing.

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov
uv run bandit -c pyproject.toml -r src -ll
```

## Conventions

- Python 3.14 or newer. Functional style: modules of pure functions with explicit inputs;
  pydantic models and NamedTuples are used only as typed records.
- All behaviour is configurable through `steersync.yaml`; no hostnames, paths or policies are
  hard coded in the source.
- Every git interaction goes through `steersync.gitops.run_git`. Never call a shell.
- New behaviour needs tests. Integration tests use real local git repositories (see
  `tests/conftest.py`), not mocks. Lint rule changes show up in the golden files under
  `tests/golden/`; regenerate them with `STEERSYNC_UPDATE_GOLDEN=1 uv run pytest
  tests/test_golden.py` and review the diff. Property tests in `tests/test_properties.py`
  use hypothesis. Tests that need POSIX file semantics carry `@posix_only`, because CI also
  runs on Windows.
- Update `CHANGELOG.md` under Unreleased.

## Releasing

A pull request that changes only `README.md` or files under `docs/` (except `docs/examples/`)
runs lint alone and is merged by CI as soon as lint passes, then released like any other.
Add the `no-automerge` label, or open it as a draft, to merge it yourself.

Every pull request merged to `main` is released automatically; nobody bumps versions or
pushes tags by hand. Only the `release:skip` label holds a merge back.

1. Write your notes under `## [Unreleased]` in `CHANGELOG.md` as part of the pull request.
2. Say how big the change is, first match wins:
   - a label `release:major`, `release:minor`, `release:patch` or `release:skip`;
   - a Conventional Commits prefix in the pull request title: `feat!:` or `BREAKING CHANGE`
     is major, `feat:` minor, every other type (`fix:`, `docs:`, `ci:`, `build(deps):` and
     so on) patch;
   - otherwise the Unreleased section decides: `### Added` or `### Removed` present is minor,
     anything else patch.
3. Merge. The `CI` workflow on `main` finds the merged pull request, computes the version
   (`scripts/prepare_release.py`), moves the Unreleased notes under `## [X.Y.Z] - date`
   (using the pull request title as the note when the section was empty), bumps
   `__version__`, the README install snippet and the pre-commit example in
   `docs/pushing.md`, and commits that to `main` as `github-actions[bot]`. The same run then builds from that commit, publishes
   to PyPI, adds the SBOM (`steersync-X.Y.Z.cdx.json`, CycloneDX 1.5 from `uv.lock`), writes
   `SHA256SUMS`, attests provenance of the wheel, sdist and SBOM, creates the annotated tag
   and the GitHub release with all four attached. Its notes are the
   changelog section, the release URL and install commands for uv, pip, wget and curl
   (`scripts/release_notes.py`). The run bumps from the newest `main`, so merges that land
   close together each get their own release.
4. A version bumped by hand in the pull request is released as it is, with its changelog
   section. To retry a release whose later steps failed, run the `CI` workflow manually on
   `main`: an unreleased version in the file is released, files already on PyPI are skipped.
   Pushing a matching `vX.Y.Z` tag by hand also works.
5. If `main` is protected against pushes by the GitHub Actions bot, add a repository secret
   `RELEASE_TOKEN` (a token allowed to bypass the protection); the workflow uses it for the
   release commit and falls back to the job token otherwise. A rejected push fails the run
   with that message and nothing is published.
6. PyPI publishing uses [trusted publishing](https://docs.pypi.org/trusted-publishers/): the
   publisher on PyPI is registered for the repository `SCGIS-Wales/steersync` and the
   workflow `ci.yml`, with no environment restriction. No API token or secret is stored
   anywhere. The publishing job must stay in the top level workflow named on PyPI: PyPI
   verifies the PEP 740 attestation against the workflow that owns the run, so publishing
   from a reusable workflow called by another file is rejected. If the publisher is ever
   re-registered under another file name, move the release jobs there.

### Before a release reaches PyPI

Every release is built once and checked before anything is uploaded: the full test matrix
(Linux, macOS, Windows, Python 3.14 and 3.15, the lowest dependency versions), `twine check`,
and the built wheel installed in a clean environment on Linux, Apple Silicon and Intel macOS
and Windows,
where it runs `--version`, `config default`, `lint docs/examples`, `doctor --kiro` and the
`steersync-mcp` entry point. A failure stops the run before the upload. PyPI files are
immutable, so a release is never replaced, only followed.

### Yanking a release

Yank a release when installing it can lose or corrupt Kiro files, leak a secret, break
`pull` or `push` for most users, or when its wheel is broken. Do not yank for a bug with a
workaround; release a fix instead.

1. Merge the fix first, so a good newer release exists before the bad one disappears from
   resolution.
2. On PyPI, *Manage project* → the release → *Options* → *Yank*, with a reason that names the
   fixed version (for example "lost local edits on pull; use 0.13.2"). pip and uv then skip
   it unless it is pinned exactly.
3. Edit the GitHub release: add "**Yanked:** reason, use X.Y.Z" at the top of the notes and
   untick *Set as the latest release* if it is still marked latest. Keep the assets so
   pinned installs and attestations still verify.
4. Add a line under the fixed version in `CHANGELOG.md`: "X.Y.Z was yanked: reason".

Never delete a release or its tag: the attestations and checksums refer to them.

## Dependency review

pip-audit checks the locked dependencies on every CI run. Pull requests can also run
GitHub dependency review: enable "Dependency graph" under Settings, Code security, then set
the repository variable `DEPENDENCY_REVIEW` to `true`.

## Repository metadata

The GitHub description, homepage and topics live in `.github/repository.yml`. The
`Repository metadata` workflow applies them when the file changes on `main`. It needs a
repository secret `REPO_ADMIN_TOKEN`: a fine grained token scoped to this repository with
"Administration: read and write". Without the secret the workflow only warns.
