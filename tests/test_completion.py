import os
from pathlib import Path

import click
import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner

from steersync import backups, cli_completion
from steersync.cli import main
from steersync.paths import backup_root


def _complete(args: list[str], incomplete: str) -> list[str]:
    completer = ShellComplete(main, {}, "steersync", "_STEERSYNC_COMPLETE")
    return [item.value for item in completer.get_completions(args, incomplete)]


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_prints_the_script(shell: str) -> None:
    result = CliRunner().invoke(main, ["completion", shell])
    assert result.exit_code == 0, result.output
    assert "_STEERSYNC_COMPLETE" in result.output
    assert f"{shell}_complete" in result.output


def test_completion_rejects_other_shells() -> None:
    assert CliRunner().invoke(main, ["completion", "powershell"]).exit_code == 2


@pytest.mark.parametrize(
    ("shell", "relative"),
    [
        ("bash", ".local/share/bash-completion/completions/steersync"),
        ("zsh", ".zfunc/_steersync"),
        ("fish", ".config/fish/completions/steersync.fish"),
    ],
)
def test_completion_install_writes_a_static_file(
    shell: str, relative: str, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    result = CliRunner().invoke(main, ["completion", shell, "--install"])
    assert result.exit_code == 0, result.output
    target = Path(env["HOME"]) / relative
    assert target.is_file()
    assert "_STEERSYNC_COMPLETE" in target.read_text(encoding="utf-8")
    assert f"written: {target}" in result.output
    if shell == "zsh":
        assert "fpath=(~/.zfunc $fpath)" in result.output
        assert "compinit" in result.output
    else:
        assert "open a new shell" in result.output
    # Shell start up files are never touched.
    assert not (Path(env["HOME"]) / ".zshrc").exists()
    assert not (Path(env["HOME"]) / ".bashrc").exists()


def test_install_path_follows_xdg(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path / "d")}
    env["XDG_CONFIG_HOME"] = str(tmp_path / "c")
    assert cli_completion.install_path("bash", env) == (
        tmp_path / "d" / "bash-completion" / "completions" / "steersync"
    )
    assert cli_completion.install_path("fish", env) == (
        tmp_path / "c" / "fish" / "completions" / "steersync.fish"
    )


def test_collections_complete_from_the_configuration(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    assert _complete(["status", "--collection"], "ste") == ["steering"]
    names = _complete(["pull", "-c"], "")
    assert {"steering", "skills", "specs"} <= set(names)
    assert _complete(["--config", str(config_file), "lint", "--collection"], "sk") == ["skills"]


def test_collection_completion_never_raises(tmp_path: Path, env: dict[str, str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("remote: [", encoding="utf-8")
    assert _complete(["--config", str(bad), "status", "--collection"], "") == []


def test_backup_ids_complete_for_restore(tmp_path: Path, env: dict[str, str]) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.md").write_text("a", encoding="utf-8")
    root = backup_root(dict(os.environ))
    first = backups.take_files(root, [work / "a.md"], label="pull")
    assert _complete(["restore"], "") == [first.stamp]
    assert _complete(["fleet", "restore"], first.stamp[:4]) == [first.stamp]
    assert _complete(["restore"], "x") == []


def test_backup_completion_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(root: Path) -> list[backups.Backup]:
        raise OSError(root)

    monkeypatch.setattr(backups, "listing", broken)
    assert _complete(["restore"], "") == []


def test_attach_ignores_commands_without_a_backup_argument() -> None:
    command = click.Command("x", params=[click.Argument(["other"])])
    cli_completion.attach_backup_completion(command)
    assert command.params[0].shell_complete(click.Context(command), "") == []
