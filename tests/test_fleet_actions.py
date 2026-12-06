"""fleet push, pull and restore, and the typed overwrite confirmation."""

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from steersync import fleet, fleet_plan, gitops, sync
from steersync.cli import main
from steersync.errors import GitError, GitLabError
from tests.conftest import STEERING, by_name, git

LOCAL = STEERING.format(n=9)


def status(repos: dict[str, Path]) -> dict[str, dict]:  # type: ignore[type-arg]
    result = CliRunner().invoke(main, ["fleet", "status", "--json"])
    return by_name(json.loads(result.stdout), repos)


def branches(central: Path, env: dict[str, str]) -> list[str]:
    out = git(
        "for-each-ref", "--format=%(refname:short)", "refs/heads/kiro-config/", cwd=central, env=env
    )
    return out.splitlines()


def test_push_two_repositories(
    fleet_env: dict[str, Path],
    central: Path,
    env: dict[str, str],
) -> None:
    before = branches(central, env)
    result = CliRunner().invoke(
        main,
        [
            "fleet",
            "push",
            "--repo",
            str(fleet_env["ahead"]),
            "--repo",
            str(fleet_env["both"]),
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("done") == 2
    new = sorted(set(branches(central, env)) - set(before))
    assert [b.split("/")[2] for b in new] == ["ahead", "both"]
    assert status(fleet_env)["ahead"]["state"] == "proposed"


def test_push_needs_a_selection_and_confirmation(fleet_env: dict[str, Path]) -> None:
    assert CliRunner().invoke(main, ["fleet", "push"]).exit_code == 2
    unknown = CliRunner().invoke(main, ["fleet", "push", "--repo", "/nowhere"])
    assert "not registered" in unknown.output
    # No terminal and no --yes: the plan, then exit 2 naming the flag; nothing pushed.
    asked = CliRunner().invoke(main, ["fleet", "push", "--all"])
    assert asked.exit_code == 2
    assert "Re-run with --yes to apply 2 steps" in asked.output
    assert status(fleet_env)["ahead"]["state"] == "local-ahead"
    planned = CliRunner().invoke(main, ["fleet", "push", "--state", "local-ahead", "--plan"])
    assert planned.exit_code == 0
    assert "push:" in planned.output
    assert "review" in planned.output
    assert status(fleet_env)["ahead"]["state"] == "local-ahead"


def test_pull_keeps_local_edits_by_default(fleet_env: dict[str, Path]) -> None:
    result = CliRunner().invoke(main, ["fleet", "pull", "--all", "--yes"])
    assert result.exit_code == 0, result.output
    assert "locally edited file(s) kept" in result.output
    rules = fleet_env["both"] / ".kiro" / "steering" / "rules.md"
    assert rules.read_text() == LOCAL
    rows = status(fleet_env)
    assert rows["behind"]["state"] == "in-sync"
    assert rows["both"]["state"] == "diverged"


def test_overwrite_is_a_plan_step_with_a_backup_and_restore(fleet_env: dict[str, Path]) -> None:
    rules = fleet_env["both"] / ".kiro" / "steering" / "rules.md"
    planned = CliRunner().invoke(
        main, ["fleet", "pull", "--repo", str(fleet_env["both"]), "--plan", "--json"]
    )
    steps = {s["id"].split(":")[0]: s for s in json.loads(planned.stdout)["steps"]}
    assert steps["overwrite"]["risk"] == "review"
    assert steps["overwrite"]["default"] is False
    kept = CliRunner().invoke(main, ["fleet", "pull", "--repo", str(fleet_env["both"]), "--yes"])
    assert kept.exit_code == 0, kept.output
    assert rules.read_text() == LOCAL
    result = CliRunner().invoke(
        main, ["fleet", "pull", "--repo", str(fleet_env["both"]), "--overwrite-local", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert rules.read_text() == STEERING.format(n=3)
    assert "backup:" in result.output
    listed = CliRunner().invoke(main, ["restore", "--list"]).output
    stamp = listed.split()[0]
    restored = CliRunner().invoke(main, ["restore", stamp, "--yes"])
    assert restored.exit_code == 0, restored.output
    assert rules.read_text() == LOCAL


def test_offline_remote_refuses_push_and_pull(
    fleet_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreachable(*args: object, **kwargs: object) -> None:
        raise GitError("git fetch failed (128): ssh: Could not resolve hostname central")

    monkeypatch.setattr(gitops, "ensure_cache_clone", unreachable)
    result = CliRunner().invoke(main, ["fleet", "push", "--state", "local-ahead", "--yes"])
    assert "offline" in result.output
    assert "skip " in result.output
    assert "Nothing to do" in result.output
    pulled = CliRunner().invoke(main, ["fleet", "pull", "--state", "central-ahead", "--yes"])
    assert "pull is disabled" in pulled.output


def test_one_failure_does_not_stop_the_batch(
    fleet_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_push = sync.push

    def flaky(config, *, workspace_root, **kwargs):  # type: ignore[no-untyped-def]
        if workspace_root.name.endswith("ahead"):
            msg = "GitLab API GET merge_requests failed with HTTP 503 after 4 attempts over 21s"
            raise GitLabError(msg)
        return real_push(config, workspace_root=workspace_root, **kwargs)

    monkeypatch.setattr(sync, "push", flaky)
    result = CliRunner().invoke(
        main,
        [
            "fleet",
            "push",
            "--repo",
            str(fleet_env["ahead"]),
            "--repo",
            str(fleet_env["both"]),
            "--yes",
        ],
    )
    assert result.exit_code == 5
    assert "HTTP 503 after 4 attempts" in result.output
    assert f"rerun: cd {fleet_env['ahead'].resolve()} && steersync push" in result.output
    assert "done" in result.output


def test_fleet_steps_run_inside_a_progress_bar(fleet_env: dict[str, Path]) -> None:
    import contextlib
    import os

    from steersync import registry
    from steersync.paths import registry_path
    from steersync.plan import run_steps
    from steersync.progress import Tick

    entries = registry.load(registry_path(os.environ)).paths()
    rows = fleet.collect(entries, os.environ).repositories
    opened: list[tuple[str, str]] = []
    ticks: list[Tick] = []

    @contextlib.contextmanager
    def open_bar(action: fleet_plan.Action, path: str) -> Any:
        opened.append((action, path))
        yield ticks.append

    ahead = str(fleet_env["ahead"].resolve())
    behind = str(fleet_env["behind"].resolve())
    runs: list[tuple[fleet_plan.Action, str]] = [("push", ahead), ("pull", behind)]
    for action, path in runs:
        sink: list[Any] = []
        plan = fleet_plan.build_fleet_plan(action, rows, os.environ, sink=sink, open_bar=open_bar)
        results = run_steps(plan, [f"{action}:{path}"])
        assert [r.ok for r in results] == [True], results
    assert opened == [("push", ahead), ("pull", behind)]
    assert ("merge-request", 1.0) in {(t.phase, t.fraction) for t in ticks}
    assert ticks[-1].phase == "apply"
    assert ticks[-1].fraction == 1.0


def test_fleet_bars_are_numbered(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    from steersync import progress_ui

    labels: list[str | None] = []

    def command_bar(config: Any, action: str, *, label: str | None = None, **_: Any) -> Any:
        labels.append(label)
        return contextlib.nullcontext(None)

    monkeypatch.setattr(progress_ui, "command_bar", command_bar)
    result = CliRunner().invoke(main, ["fleet", "pull", "--all", "--yes"])
    assert result.exit_code == 0, result.output
    assert labels
    assert all(
        label is not None and label.startswith(f"{n} of ") for n, label in enumerate(labels, 1)
    )
