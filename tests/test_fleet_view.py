"""The fleet application's view model: pure functions, no terminal."""

import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import fleet, registry
from steersync.cli import main
from steersync.fleet import Counts, FileChange, FleetReport, Outcome, RemoteStatus, RepoStatus
from steersync.fleet_view import (
    RowRun,
    View,
    after_batch,
    bar_text,
    count_cell,
    detail_lines,
    headline,
    layout,
    merge_request_links,
    overwrite_lines,
    proposal_cell,
    pull_cell,
    reason,
    refusals,
    rows,
    run_cell,
    select_actionable,
    state_cell,
    status_text,
    table_cells,
    targets,
    title_line,
    toast_text,
    toggle,
    total_fraction,
    ui_mode,
    with_run,
)
from steersync.paths import registry_path


def view_of(fleet_env: dict[str, Path]) -> View:
    return View(fleet.collect(registry.load(registry_path(os.environ)).paths(), os.environ))


def test_select_actionable_skips_global_and_toggles(
    fleet_env: dict[str, Path], config_file: Path
) -> None:
    report = fleet.collect(
        registry.load(registry_path(os.environ)).paths(), os.environ, include_global=True
    )
    once = select_actionable(View(report))
    states = {r.state for r in report.repositories if r.path in once.selected}
    assert states == {"local-ahead", "central-ahead", "diverged"}
    assert fleet.GLOBAL_PATH not in once.selected
    assert select_actionable(once).selected == frozenset()


def test_targets_fall_back_to_the_cursor(fleet_env: dict[str, Path]) -> None:
    view = view_of(fleet_env)
    ahead = str(fleet_env["ahead"].resolve())
    assert [r.path for r in targets(view, "push", ahead)] == [ahead]
    assert targets(view, "push", str(fleet_env["same"].resolve())) == ()
    both = str(fleet_env["both"].resolve())
    behind = str(fleet_env["behind"].resolve())
    selected = toggle(toggle(view, both), behind)
    assert [r.path for r in targets(selected, "overwrite", None)] == [both]
    assert refusals(selected, "overwrite", None, "") == (
        f"Not overwriting: {behind} (no local edits to overwrite)"
    )
    assert refusals(selected, "pull", None, "") is None
    assert toggle(selected, both).selected == frozenset({behind})


def test_cells() -> None:
    assert count_cell(Counts()) == "·"
    assert count_cell(Counts(31, 0, 0)) == "+31 ~0 -0"
    row = RepoStatus(path="/r", project="p", remote="u", state="proposed", merge_request_iid=9)
    assert proposal_cell(row) == "!9"
    assert state_cell(row)[0] == "◆ proposed"
    assert proposal_cell(row.model_copy(update={"merge_request_iid": None})) == ""
    assert (
        proposal_cell(
            RepoStatus(path="/r", project="p", remote="u", state="in-sync", proposals=("a", "b"))
        )
        == "2 open"
    )


def test_pull_cell_and_offline_state() -> None:
    row = RepoStatus(
        path="/r",
        project="p",
        remote="u",
        state="diverged",
        pull=Counts(0, 1, 0),
        conflicts=("steering/a.md",),
        offline=True,
    )
    assert pull_cell(row) == "+0 ~1 -0, 1 both"
    assert pull_cell(row.model_copy(update={"pull": Counts()})) == "1 both"
    assert pull_cell(row.model_copy(update={"pull": Counts(), "conflicts": ()})) == "·"
    assert state_cell(row)[0] == "⇅ diverged (offline)"


@pytest.mark.parametrize(
    ("width", "expected"),
    [(140, "side"), (120, "side"), (100, "below"), (80, "below"), (79, "hidden"), (60, "hidden")],
)
def test_layout(width: int, expected: str) -> None:
    assert layout(width) == expected


def test_ui_mode() -> None:  # Review Focus 2
    tty = {"stdin_tty": True, "stdout_tty": True, "plain_flag": False}
    assert ui_mode("auto", env={"TERM": "xterm-256color"}, **tty) == "tui"
    assert ui_mode("auto", env={"TERM": "dumb"}, **tty) == "plain"
    assert ui_mode("auto", env={}, **tty) == "plain"
    assert ui_mode("auto", env={"TERM": "xterm", "CI": "true"}, **tty) == "plain"
    assert ui_mode("auto", env={"TERM": "xterm", "CI": "0"}, **tty) == "tui"
    assert ui_mode("auto", env={"TERM": "xterm", "STEERSYNC_PLAIN": "1"}, **tty) == "plain"
    assert ui_mode("plain", env={"TERM": "xterm"}, **tty) == "plain"
    assert (
        ui_mode("tui", env={"TERM": "xterm"}, stdin_tty=True, stdout_tty=False, plain_flag=False)
        == "plain"
    )
    assert (
        ui_mode("auto", env={"TERM": "xterm"}, stdin_tty=False, stdout_tty=True, plain_flag=False)
        == "plain"
    )
    assert (
        ui_mode("auto", env={"TERM": "xterm"}, stdin_tty=True, stdout_tty=True, plain_flag=True)
        == "plain"
    )


def test_bare_fleet_without_a_terminal_never_starts_the_app(  # Review Focus 2
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("steersync.fleet_app.run", lambda deps: pytest.fail("application started"))
    result = CliRunner().invoke(main, ["fleet"])
    assert result.exit_code == 0
    assert "Repository" in result.output
    plain = CliRunner().invoke(main, ["fleet", "--plain"])
    assert plain.exit_code == 0
    assert "Repository" in plain.output


def _report() -> FleetReport:
    remote = RemoteStatus(
        url="gitlab.example.com:acme/configs",
        commit="d52d9192abcdef",
        offline=False,
        cache_age_seconds=10.0,
    )
    rows_ = (
        RepoStatus(
            path="/home/jdoe/code/app",
            project="acme/app",
            remote="u",
            state="local-ahead",
            push=Counts(2, 0, 0),
            files=(
                FileChange("steering", "a.md", "push", "add"),
                FileChange("steering", "b.md", "push", "add"),
            ),
            proposals=("x",),
        ),
        RepoStatus(path="/home/jdoe/code/api", project="acme/api", remote="u", state="in-sync"),
        RepoStatus(
            path="/home/jdoe/code/gone",
            project=None,
            remote=None,
            state="missing",
            error="path no longer exists",
        ),
        RepoStatus(
            path="~/.kiro",
            project="global",
            remote="u",
            state="central-ahead",
            pull=Counts(1, 0, 0),
        ),
    )
    return FleetReport(remotes=(remote,), repositories=rows_)


def test_headline_title_and_filter() -> None:
    view = View(_report())
    assert headline(view) == "3 repositories · 2 need attention"
    picked = toggle(view, "/home/jdoe/code/app")._replace(query="API")
    assert (
        headline(picked) == "3 repositories · 2 need attention · 1 selected · filter 'API': 1 shown"
    )
    assert [r.path for r in rows(picked)] == ["/home/jdoe/code/api"]
    assert title_line(view.report, "0.12.0") == (
        "steersync fleet 0.12.0   central gitlab.example.com:acme/configs @ d52d9192   "
        "refreshed 10s ago"
    )
    offline = view.report.remotes[0].model_copy(update={"offline": True, "cache_age_seconds": None})
    broken = offline.model_copy(update={"error": "unreachable"})
    report = view.report.model_copy(update={"remotes": (offline, broken)})
    line = title_line(report, "1")
    assert "offline, cached copy unknown age" in line
    assert "central gitlab.example.com:acme/configs: unreachable" in line


def test_table_cells_and_runs() -> None:
    view = toggle(View(_report()), "/home/jdoe/code/app")
    app, _, gone, kiro = view.report.repositories
    cells = table_cells(view, app, "/home/jdoe")
    assert [c[0] for c in cells] == ["●", "~/code/app", "↑ local-ahead", "+2 ~0 -0", "·", "1 open"]
    assert [c[0] for c in table_cells(view, gone, "/home/jdoe")][1:3] == [
        "~/code/gone",
        "∅ missing",
    ]
    assert table_cells(view, kiro, "")[1][0] == "~/.kiro (global)"
    running = with_run(view, app.path, RowRun("running", 0.5, "writing objects"))
    assert table_cells(running, app, "")[2][0] == bar_text(0.5)
    assert run_cell(RowRun("failed", 1.0, "x"))[0] == "✗ failed"
    assert run_cell(RowRun("queued", 0.0, ""))[0] == "… queued"


def test_detail_lines() -> None:
    app, _, gone, _ = _report().repositories
    lines = detail_lines(app, "/home/jdoe")
    assert lines[:3] == ["~/code/app", "acme/app", "2 files to push, none to pull"]
    assert "steering" in lines
    assert "  push add    a.md" in lines
    assert lines.index("1 open proposal") < lines.index("steering")
    assert detail_lines(gone, "")[-1] == "path no longer exists"
    failed = detail_lines(app, "", run=RowRun("failed", 1.0, "git push failed"))
    assert "✗ failed: git push failed" in failed
    mr = app.model_copy(
        update={
            "merge_request": "https://gitlab.example.com/acme/configs/-/merge_requests/9",
            "merge_request_iid": 9,
            "offline": True,
            "conflicts": ("s/a",),
        }
    )
    lines = detail_lines(mr, "")
    assert "merge request !9 (m opens, u copies)" in lines
    # The link comes before the file list, so a long list never pushes it out of sight.
    url = "https://gitlab.example.com/acme/configs/-/merge_requests/9"
    assert lines.index(url) == lines.index("merge request !9 (m opens, u copies)") + 1
    assert all(not line.startswith("  push") for line in lines[: lines.index(url)])
    assert "offline: cached copy, push and pull are disabled" in lines
    assert "2 files to push, none to pull, 1 changed on both sides" in lines
    short = detail_lines(app, "", limit=4)
    assert len(short) == 4
    assert short[-1].startswith("and ")


def test_batch_helpers() -> None:
    view = View(_report())
    app, api, *_ = view.report.repositories
    paths = [app.path, api.path]
    assert total_fraction(view, []) == 0.0
    assert total_fraction(view, paths) == 0.0
    view = with_run(view, app.path, RowRun("running", 0.5, ""))
    assert total_fraction(view, paths) == 0.25
    view = with_run(view, api.path, RowRun("failed", 0.1, "x"))
    assert total_fraction(view, paths) == 0.75
    gone = view.report.repositories[2]
    view = with_run(view, gone.path, RowRun("skipped", 0.0, "interrupted"))
    fresh = after_batch(toggle(view, app.path), view.report)
    assert dict(fresh.runs) == {
        api.path: RowRun("failed", 0.1, "x"),
        gone.path: RowRun("skipped", 0.0, "interrupted"),
    }
    assert fresh.selected == frozenset()
    outcomes = [
        Outcome(path="a", project=None, action="push", status="done", detail="ok"),
        Outcome(path="b", project=None, action="push", status="failed", detail="no"),
        Outcome(path="c", project=None, action="push", status="skipped", detail="interrupted"),
    ]
    assert toast_text("push", outcomes) == "Pushed 1 · failed 1 · skipped 1"
    assert toast_text("pull", outcomes[:1]) == "Pulled 1"
    url = "https://gitlab.example.com/acme/configs/-/merge_requests/9"
    linked = [
        outcomes[0].model_copy(update={"path": "/home/jdoe/work/app", "merge_request": url}),
        outcomes[1].model_copy(update={"merge_request": url}),  # failed: not offered
        outcomes[2],
    ]
    assert merge_request_links(linked) == [f"app: {url}"]
    assert (
        status_text("push", 1, 3, app, "writing objects") == "Pushing 1 of 3  app: writing objects"
    )
    assert status_text("pull", 2, 3, view.report.repositories[3], "") == "Pulling 2 of 3  ~/.kiro"


def test_bar_text() -> None:
    assert bar_text(0.0).endswith(" 0%")
    assert bar_text(1.0).endswith("100%")
    assert bar_text(0.62) == "━━━━━━━╸──── 62%"
    assert bar_text(2.0) == "━" * 12 + " 100%"


def test_overwrite_lines_are_bounded() -> None:
    row = RepoStatus(
        path="/home/jdoe/r",
        project="p",
        remote="u",
        state="diverged",
        conflicts=tuple(f"steering/{n}.md" for n in range(20)),
    )
    lines = overwrite_lines([row], "/home/jdoe")
    assert len(lines) == 16
    assert lines[0] == "~/r: steering/0.md"
    assert lines[-1] == "and 5 more"
    assert overwrite_lines([row.model_copy(update={"conflicts": ("a",)})], "") == [
        "/home/jdoe/r: a"
    ]


def test_reason_matches_the_fleet_rules() -> None:
    row = RepoStatus(path="/r", project="p", remote="u", state="central-ahead", pull=Counts(1))
    assert reason(row, "push") == fleet.push_reason(row)
    assert reason(row, "pull") is None
    assert reason(row, "overwrite") == "no local edits to overwrite"
