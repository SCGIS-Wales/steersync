"""steersync.central.yaml: format version and minimum client version of the central repository."""

import logging
from pathlib import Path

import pytest

from steersync import __version__, central_meta, sync
from steersync.central_meta import CENTRAL_META_FILE, CentralMeta, parse_version, upgrade_needed
from steersync.config import Config
from steersync.errors import ClientTooOldError, ConfigError
from steersync.paths import global_steering_dir
from tests.conftest import CentralCommit


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("0.12.0", "0.12.1"),
        ("0.9.9", "0.12.0"),
        ("0.12", "0.12.1"),
        ("1.0.dev1", "1.0a1"),
        ("1.0a1", "1.0b1"),
        ("1.0b2", "1.0rc1"),
        ("1.0rc1", "1.0"),
        ("1.0", "1.0.post1"),
        ("1.0a1.dev1", "1.0a1"),
        ("1.0.post1.dev1", "1.0.post1"),
        ("0.12.4", "v0.13.0"),
    ],
)
def test_versions_sort_like_pep_440(older: str, newer: str) -> None:
    assert parse_version(older) < parse_version(newer)


def test_versions_ignore_trailing_zeros_and_local_labels() -> None:
    assert parse_version("1.0") == parse_version("1.0.0") == parse_version("1.0.0+local.1")
    with pytest.raises(ValueError, match="not a version"):
        parse_version("latest")


def test_absent_or_empty_file_means_format_one(tmp_path: Path) -> None:
    assert central_meta.load_central_meta(tmp_path) == CentralMeta(format=1, min_client=None)
    (tmp_path / CENTRAL_META_FILE).write_text("")
    assert central_meta.load_central_meta(tmp_path) == CentralMeta()
    assert upgrade_needed(CentralMeta()) is None


def test_file_is_read_and_unknown_keys_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / CENTRAL_META_FILE).write_text("format: 1\nmin_client: 0.12.0\nowner: jdoe\n")
    with caplog.at_level(logging.WARNING):
        meta = central_meta.load_central_meta(tmp_path)
    assert meta == CentralMeta(format=1, min_client="0.12.0")
    assert "unknown key(s) owner" in caplog.text


@pytest.mark.parametrize(
    ("text", "detail"),
    [
        ("format: [1\n", "cannot be read"),
        ("- 1\n", "must be a mapping"),
        ("format: two\n", "format"),
        ("format: 0\n", "format"),
        ("format: true\n", "format"),
        ("min_client: 0.12\n", "in quotes"),
        ("min_client: soon\n", "not a version"),
    ],
)
def test_malformed_file_is_a_config_error_naming_it(tmp_path: Path, text: str, detail: str) -> None:
    (tmp_path / CENTRAL_META_FILE).write_text(text)
    with pytest.raises(ConfigError, match=CENTRAL_META_FILE) as caught:
        central_meta.load_central_meta(tmp_path)
    assert detail in str(caught.value)


def test_upgrade_needed_messages() -> None:
    assert upgrade_needed(CentralMeta(min_client=__version__)) is None
    assert upgrade_needed(CentralMeta(min_client="0.1.0")) is None
    message = upgrade_needed(CentralMeta(min_client="99.0.0"), "0.12.4")
    assert message == (
        "the central repository needs steersync 99.0.0 or later (you have 0.12.4); "
        "upgrade with: uv tool upgrade steersync"
    )
    newer_format = upgrade_needed(CentralMeta(format=2), "0.12.4")
    assert newer_format is not None
    assert "layout format 2" in newer_format
    assert "uv tool upgrade steersync" in newer_format


def _require_newer(work: Path) -> None:
    (work / CENTRAL_META_FILE).write_text('format: 1\nmin_client: "99.0"\n')


def test_too_old_client_pulls_with_a_warning_but_cannot_push(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    central_commit: CentralCommit,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync, "_warned_upgrades", set())
    central_commit(_require_newer)
    with caplog.at_level(logging.WARNING):
        result = sync.pull(config, workspace_root=project, env=env)
        sync.pull(config, workspace_root=project, env=env)
    assert (global_steering_dir(config, env) / "rules.md").is_file()
    assert result.upgrade_needed is not None
    assert "needs steersync 99.0 or later" in result.upgrade_needed
    assert caplog.text.count("needs steersync 99.0") == 1

    status = sync.status(config, workspace_root=project, env=env)
    assert status.upgrade_needed == result.upgrade_needed

    steering = project / ".kiro" / "steering"
    (steering / "api.md").write_text("---\ninclusion: always\n---\n# API\n\nUse REST.\n")
    with pytest.raises(ClientTooOldError, match="uv tool upgrade steersync") as caught:
        sync.push(config, workspace_root=project, env=env)
    assert caught.value.exit_code == 10

    with sync.central_lock(config, env, sync.central_url(config)):
        snapshot = sync.refresh_central(config, env, sync.central_url(config))
    assert snapshot.upgrade_needed == result.upgrade_needed


def test_current_client_sees_no_notice(
    config: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    result = sync.pull(config, workspace_root=project, env=env)
    assert result.upgrade_needed is None
    assert sync.status(config, workspace_root=project, env=env).upgrade_needed is None
