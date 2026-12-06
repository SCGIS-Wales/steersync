"""The command line progress bar of push and pull."""

import io
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from rich.console import Console

from steersync import progress_ui
from steersync.cli import main
from steersync.config import Config
from steersync.progress import Tick
from steersync.progress_ui import bar, command_bar, enabled

PUSH = {"lint": 5, "refresh": 15, "commit": 5, "transfer": 55, "merge-request": 20}


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def _console() -> tuple[Console, io.StringIO]:
    output = io.StringIO()
    return Console(file=output, force_terminal=True, width=80), output


def test_bar_completes_without_git_fractions() -> None:  # Review Focus 3
    console, output = _console()
    with bar(console, "push", PUSH, dict.fromkeys(PUSH, 0.01)) as on_tick:
        for phase in PUSH:
            on_tick(Tick(phase, None, phase))  # type: ignore[arg-type]
        on_tick(Tick("merge-request", 1.0, "pushed"))
    assert "100%" in output.getvalue()


def test_bar_moves_between_ticks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_ui, "REFRESH_PER_SECOND", 100)
    console, output = _console()
    now = [0.0]
    with bar(console, "pull", {"refresh": 60, "apply": 40}, {}, clock=lambda: now[0]) as on_tick:
        on_tick(Tick("refresh", None, "refreshing the central repository"))
        now[0] = 0.5
        for _ in range(200):
            if "30%" in output.getvalue():
                break
            time.sleep(0.01)
    assert "30%" in output.getvalue()
    assert "refreshing the central repository" in output.getvalue()


def test_a_failed_run_is_not_drawn_complete() -> None:
    console, output = _console()

    def failing_run() -> None:
        with bar(console, "push", PUSH, {}) as on_tick:
            on_tick(Tick("lint", 1.0, "linted"))
            raise RuntimeError("central repository unreachable")

    with pytest.raises(RuntimeError):
        failing_run()
    assert "100%" not in output.getvalue()


def test_enabled() -> None:
    assert enabled(quiet=False, as_json=False, stderr_tty=True)
    assert not enabled(quiet=True, as_json=False, stderr_tty=True)
    assert not enabled(quiet=False, as_json=True, stderr_tty=True)
    assert not enabled(quiet=False, as_json=False, stderr_tty=False)


def test_command_bar_follows_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    with command_bar(Config(), "pull", quiet=False, as_json=False) as on_tick:
        assert on_tick is None
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    with command_bar(Config(), "pull", label="1 of 2 ~/code/api", quiet=True, as_json=False) as off:
        assert off is None
    with command_bar(Config(), "pull", quiet=False, as_json=False) as on_tick:
        assert on_tick is not None
        on_tick(Tick("apply", 1.0, "applied 0 change(s)"))


def test_no_bar_without_a_terminal(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["pull"])
    assert result.exit_code == 0, result.output
    assert "%" not in result.stderr
