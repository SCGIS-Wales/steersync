import json
import re
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import support_bundle
from steersync.cli import main
from steersync.config import load_config

TOKEN = "glpat-xxxxxxxxxxxxxxxxxxxx"
PASSWORD = "s3cretpassw0rd"
PLAIN_TOKEN = "plainvalue123456"


@pytest.fixture
def secret_config(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> Path:
    """A configuration and environment full of planted secrets."""
    text = config_file.read_text(encoding="utf-8")
    text += (
        "gitlab:\n"
        f"  api_url: https://jdoe:{PASSWORD}@gitlab.example.com/api/v4\n"
        "collections:\n"
        "  notes:\n"
        f"    description: pasted {TOKEN} by mistake\n"
        "    workspace_path: .kiro/notes\n"
    )
    config_file.write_text(text, encoding="utf-8")
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    monkeypatch.setenv("STEERSYNC_GITLAB_PROJECT", f"https://jdoe:{PASSWORD}@x.example.com/a")
    monkeypatch.setenv("KIRO_API_KEY", PLAIN_TOKEN)
    monkeypatch.setenv("GITLAB_HOST", PLAIN_TOKEN)
    monkeypatch.chdir(tmp_path)
    return config_file


def _entries(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}


def test_bundle_has_everything_and_no_secret(secret_config: Path, tmp_path: Path) -> None:
    result = CliRunner().invoke(main, ["doctor", "--bundle"])
    assert result.exit_code == 0, result.output
    written = re.search(r"written: (\S+)", result.output)
    ident = re.search(r"correlation id: (\S+)", result.output)
    assert written
    assert ident
    path = Path(written.group(1))
    assert path.parent == tmp_path
    assert re.fullmatch(r"steersync-support-\d{8}T\d{6}Z\.zip", path.name)
    uuid.UUID(ident.group(1))
    entries = _entries(path)
    assert set(entries) == {
        "README.txt",
        "config.json",
        "versions.json",
        "environment.txt",
        "doctor.txt",
        "doctor-kiro.json",
        "fleet-doctor.json",
        "log.txt",
    }
    for name, text in entries.items():
        assert TOKEN not in text, name
        assert PASSWORD not in text, name
        assert PLAIN_TOKEN not in text, name
    assert ident.group(1) in entries["README.txt"]
    assert "doctor.txt" in entries["README.txt"]
    config = json.loads(entries["config.json"])
    assert config["gitlab"]["api_url"] == "https://***gitlab.example.com/api/v4"
    assert "***" in config["collections"]["notes"]["description"]
    versions = json.loads(entries["versions.json"])
    assert {"steersync", "python", "git", "platform", "kiro_cli"} <= set(versions)
    assert versions["git"].startswith("git version") or versions["git"][0].isdigit()
    assert "GITLAB_TOKEN=<set>" in entries["environment.txt"]
    assert "KIRO_API_KEY=<set>" in entries["environment.txt"]
    assert "GITLAB_HOST=<set>" in entries["environment.txt"]
    assert "STEERSYNC_CONFIG=" in entries["environment.txt"]
    assert "gitlab token: GITLAB_TOKEN set" in entries["doctor.txt"]
    assert "kiro-cli: not found" in entries["doctor.txt"]
    assert json.loads(entries["doctor-kiro.json"])["cli_path"] is None
    assert isinstance(json.loads(entries["fleet-doctor.json"]), list)
    assert "no log file" in entries["log.txt"]
    # The command's own output goes on working after the capture.
    again = CliRunner().invoke(main, ["doctor"])
    assert "gitlab token: GITLAB_TOKEN set" in again.output


def test_bundle_to_a_chosen_path(secret_config: Path, tmp_path: Path) -> None:
    target = tmp_path / "out" / "support.zip"
    result = CliRunner().invoke(main, ["doctor", "--bundle", str(target)])
    assert result.exit_code == 0, result.output
    assert f"written: {target}" in result.output
    assert "README.txt" in _entries(target)


def test_bundle_records_a_failing_doctor(
    secret_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from steersync import gitops
    from steersync.errors import GitError

    def broken(config: object) -> str:
        raise GitError("git is not installed")

    monkeypatch.setattr(gitops, "git_version", broken)
    target = tmp_path / "support.zip"
    result = CliRunner().invoke(main, ["doctor", "--bundle", str(target)])
    assert result.exit_code == 0, result.output
    entries = _entries(target)
    assert "git is not installed" in entries["doctor.txt"]
    assert "(exit code" in entries["doctor.txt"]
    assert json.loads(entries["versions.json"])["git"].startswith("unavailable:")


def test_bundle_records_unexpected_failures(
    secret_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from steersync import fleet_doctor, transport

    def boom(*args: object) -> str:
        raise RuntimeError(f"boom {TOKEN}")

    def no_fleet(*args: object, **kwargs: object) -> list[object]:
        raise OSError("registry unreadable")

    monkeypatch.setattr(transport, "transport_line", boom)
    monkeypatch.setattr(fleet_doctor, "run", no_fleet)
    target = tmp_path / "support.zip"
    assert CliRunner().invoke(main, ["doctor", "--bundle", str(target)]).exit_code == 0
    entries = _entries(target)
    assert "(failed: RuntimeError: boom ***" in entries["doctor.txt"]
    assert TOKEN not in entries["doctor.txt"]
    assert json.loads(entries["fleet-doctor.json"])[0]["detail"] == "registry unreadable"


def test_build_includes_the_tail_of_a_log_file(tmp_path: Path, env: dict[str, str]) -> None:
    log_file = tmp_path / "steersync.log"
    log_file.write_text(
        "".join(f"line {n}\n" for n in range(300)) + f"token {TOKEN}\n", encoding="utf-8"
    )
    config = load_config(env=env)
    now = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)
    ident, entries = support_bundle.build(
        config,
        {},
        doctor_text="",
        kiro={},
        fleet_checks=[],
        log_file=log_file,
        correlation_id="fixed-id",
        now=now,
    )
    assert ident == "fixed-id"
    assert "log.txt" not in entries
    lines = entries["steersync.log"].splitlines()
    assert len(lines) == 200
    assert lines[0] == "line 101"
    assert lines[-1] == "token ***"
    assert entries["environment.txt"] == "(none)\n"
    assert "2026-12-06T09:30:00+00:00" in entries["README.txt"]
    assert support_bundle.default_path(now).name == "steersync-support-20261206T093000Z.zip"


def test_write_replaces_an_existing_zip(tmp_path: Path) -> None:
    target = tmp_path / "b.zip"
    support_bundle.write(target, {"a.txt": "one"})
    support_bundle.write(target, {"b.txt": "two"})
    assert _entries(target) == {"b.txt": "two"}
