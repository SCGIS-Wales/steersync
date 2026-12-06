"""The GitHub release notes written by the CI workflow."""

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_notes.py"
spec = importlib.util.spec_from_file_location("release_notes", SCRIPT)
assert spec is not None
assert spec.loader is not None
release_notes = importlib.util.module_from_spec(spec)
sys.modules["release_notes"] = release_notes
spec.loader.exec_module(release_notes)

CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.0] - 2026-12-06

### Added

- New thing.

## [1.1.0] - 2026-12-01

- Old thing.
"""


def test_changelog_section_is_only_that_version() -> None:
    assert release_notes.changelog_section(CHANGELOG, "1.2.0") == "### Added\n\n- New thing."
    assert release_notes.changelog_section(CHANGELOG, "1.1.0") == "- Old thing."
    assert release_notes.changelog_section(CHANGELOG, "9.9.9") == ""


def test_notes_carry_url_commands_platforms_and_assets() -> None:
    notes = release_notes.release_notes(CHANGELOG, "1.2.0", "acme/steersync")
    assert notes.startswith("### Added\n\n- New thing.")
    base = "https://github.com/acme/steersync/releases/download/v1.2.0"
    assert "Release page: https://github.com/acme/steersync/releases/tag/v1.2.0" in notes
    assert 'uv tool install "steersync==1.2.0"' in notes
    assert 'uv tool install "steersync[mcp]==1.2.0"' in notes
    assert 'pip install "steersync==1.2.0"' in notes
    assert f"wget {base}/steersync-1.2.0-py3-none-any.whl" in notes
    assert f"curl -LO {base}/steersync-1.2.0-py3-none-any.whl" in notes
    assert f"[`steersync-1.2.0.tar.gz`]({base}/steersync-1.2.0.tar.gz)" in notes
    assert f"[`SHA256SUMS`]({base}/SHA256SUMS)" in notes
    assert f"[`steersync-1.2.0.cdx.json`]({base}/steersync-1.2.0.cdx.json)" in notes
    assert "CONTRIBUTING.md#yanking-a-release" in notes
    assert "macOS Apple Silicon" in notes
    assert "macOS Intel" in notes
    assert "gh attestation verify steersync-1.2.0-py3-none-any.whl --repo acme/steersync" in notes


def test_a_version_without_a_section_still_gets_notes() -> None:
    notes = release_notes.release_notes(CHANGELOG, "3.0.0", "acme/steersync")
    assert notes.startswith("No notable changes.")


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG, "utf-8")
    code = release_notes.main(
        ["--version", "1.2.0", "--repo", "acme/steersync", "--changelog", str(changelog)]
    )
    assert code == 0
    assert "## Install" in capsys.readouterr().out
