"""Write the GitHub release notes for one version.

Used by the CI workflow after every release. The notes are the version's section of
``CHANGELOG.md`` followed by the release URL, install commands for uv, pip, wget and
curl, the platforms the wheel runs on, the attached files and how to verify them.

    python scripts/release_notes.py --version 0.12.0 --repo owner/name > notes.md
"""

import argparse
import sys
from pathlib import Path

SECTION_HEADING = "## ["


def changelog_section(changelog: str, version: str) -> str:
    """Return the body of ``## [version]`` in the changelog, or an empty string."""
    lines = changelog.splitlines()
    start = f"{SECTION_HEADING}{version}]"
    body: list[str] = []
    inside = False
    for line in lines:
        if line.startswith(start):
            inside = True
            continue
        if inside and line.startswith(SECTION_HEADING):
            break
        if inside:
            body.append(line)
    return "\n".join(body).strip()


def install_section(version: str, repo: str) -> str:
    """Return the install, platform, asset and verification part of the notes."""
    tag = f"v{version}"
    page = f"https://github.com/{repo}/releases/tag/{tag}"
    base = f"https://github.com/{repo}/releases/download/{tag}"
    wheel = f"steersync-{version}-py3-none-any.whl"
    sdist = f"steersync-{version}.tar.gz"
    sbom = f"steersync-{version}.cdx.json"
    return f"""## Install

Release page: {page}

### uv (recommended)

```bash
uv tool install "steersync=={version}"          # steersync on PATH, from PyPI
uv tool install "steersync[mcp]=={version}"     # with the MCP server for Kiro
uvx --from "steersync=={version}" steersync --help  # run once without installing
uv tool install {base}/{wheel}  # straight from this release
```

uv downloads Python 3.14 when it is missing.

### pip

```bash
pip install "steersync=={version}"
pip install "steersync[mcp]=={version}"
```

### wget or curl (offline and mirror installs)

```bash
wget {base}/{wheel}
wget {base}/SHA256SUMS
# or: curl -LO {base}/{wheel} -LO {base}/SHA256SUMS
shasum -a 256 --check --ignore-missing SHA256SUMS
uv tool install ./{wheel}
```

### Platforms

One wheel, `py3-none-any`, for every platform with Python 3.14 or later:

| Platform | Wheel |
| --- | --- |
| macOS Apple Silicon (arm64) | `{wheel}` |
| macOS Intel (x86_64) | `{wheel}` |
| Linux (x86_64, arm64) | `{wheel}` |
| Windows (x86_64) | `{wheel}` |

### Assets

| File | Contents |
| --- | --- |
| [`{wheel}`]({base}/{wheel}) | The wheel |
| [`{sdist}`]({base}/{sdist}) | The source distribution |
| [`{sbom}`]({base}/{sbom}) | Software bill of materials (CycloneDX 1.5) \
of the locked runtime dependencies, with the `mcp` extra |
| [`SHA256SUMS`]({base}/SHA256SUMS) | SHA-256 checksums of all three |

Verify the build provenance with
`gh attestation verify {wheel} --repo {repo}` (the SBOM is attested the same way).

A release with a serious defect is yanked on PyPI and marked in its notes; see
[Yanking a release](https://github.com/{repo}/blob/main/CONTRIBUTING.md#yanking-a-release).
"""


def release_notes(changelog: str, version: str, repo: str) -> str:
    """Return the complete release notes."""
    section = changelog_section(changelog, version) or "No notable changes."
    return f"{section}\n\n{install_section(version, repo)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0] if __doc__ else "")
    parser.add_argument("--version", required=True)
    parser.add_argument("--repo", required=True, help="owner/name on GitHub")
    parser.add_argument("--changelog", default="CHANGELOG.md")
    args = parser.parse_args(argv)
    changelog = Path(args.changelog).read_text("utf-8")
    sys.stdout.write(release_notes(changelog, args.version, args.repo))
    return 0


if __name__ == "__main__":
    sys.exit(main())
