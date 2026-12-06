"""The full screen fleet application, driven by Textual's pilot over real repositories."""

import asyncio
import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner
from textual.pilot import Pilot
from textual.widgets import DataTable, ProgressBar, RichLog, Static

from steersync import fleet, fleet_app, gitops, registry
from steersync.cli import main
from steersync.config import Config
from steersync.fleet import Outcome, RepoStatus
from steersync.fleet_app import LINK_TOAST_SECONDS, Deps, FleetApp, OverwriteScreen, TextScreen
from steersync.fleet_view import Action, headline, rows, toast_text
from steersync.paths import registry_path
from steersync.progress import OnTick, Tick

Run = Callable[[Action, RepoStatus, OnTick], Outcome]


def done(action: Action, row: RepoStatus, detail: str = "ok", **extra: object) -> Outcome:
    return Outcome.model_validate(
        {
            "path": row.path,
            "project": row.project,
            "action": "push" if action == "push" else "pull",
            "status": "done",
            "detail": detail,
            **extra,
        }
    )


def app_for(
    fleet_env: dict[str, Path],
    calls: list[tuple[str, str]] | None = None,
    *,
    run: Run | None = None,
    opened: list[str] | None = None,
    copied: list[str] | None = None,
) -> FleetApp:
    paths = registry.load(registry_path(os.environ)).paths()
    seen = calls if calls is not None else []

    def default(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        on_tick(Tick("merge-request" if action == "push" else "apply", 1.0, "done"))
        return done(action, row)

    def recorded(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        seen.append((action, row.path))
        return (run or default)(action, row, on_tick)

    return FleetApp(
        Deps(
            collect=lambda g: fleet.collect(paths, os.environ, include_global=g),
            run=recorded,
            open_url=(opened if opened is not None else []).append,
            copy=copied.append if copied is not None else None,
            version="0.12.0",
            home=str(Path.home()),
            ui=Config().ui,
            include_global=False,
        )
    )


async def ready(app: FleetApp, pilot: Pilot[list[Outcome]]) -> None:
    """Wait until the report has arrived and every worker has finished."""
    await app.workers.wait_for_complete()
    await pilot.pause()


def path_of(fleet_env: dict[str, Path], name: str) -> str:
    return str(fleet_env[name].resolve())


def move_to(app: FleetApp, path: str) -> None:
    table = app.query_one("#repos", DataTable)
    table.move_cursor(row=[r.path for r in rows(app.view)].index(path))


def test_table_detail_and_filter(fleet_env: dict[str, Path]) -> None:
    async def scenario() -> None:
        app = app_for(fleet_env)
        async with app.run_test(size=(140, 30)) as pilot:
            assert app.query_one("#empty", Static).display  # reading, before the report
            await ready(app, pilot)
            table = app.query_one("#repos", DataTable)
            assert table.row_count == 7
            assert all(not row.is_global() for row in rows(app.view))
            assert headline(app.view).startswith("7 repositories")
            assert app.query_one("#detail").display
            move_to(app, path_of(fleet_env, "ahead"))
            await pilot.pause()
            assert "1 file to push" in str(app.query_one("#detail", Static).render())
            await pilot.press("d")
            assert not app.query_one("#detail").display
            await pilot.press("enter")  # the table's enter shows it again
            assert app.query_one("#detail").display
            await pilot.press("/", *"ahead", "enter")
            assert table.row_count == 1
            await pilot.press("/", "escape")
            assert table.row_count == 7

    asyncio.run(scenario())


def test_narrow_terminal_and_resize(fleet_env: dict[str, Path]) -> None:  # Review Focus 1
    async def scenario() -> None:
        app = app_for(fleet_env)
        async with app.run_test(size=(60, 16)) as pilot:
            await ready(app, pilot)
            assert not app.query_one("#detail").display
            await pilot.press("enter")  # full screen details on a narrow terminal
            assert isinstance(app.screen, TextScreen)
            await pilot.press("escape")
            await pilot.resize_terminal(100, 30)
            await pilot.pause()
            assert app.query_one("#detail").display
            assert app.query_one("#main").has_class("-below")
            await pilot.resize_terminal(140, 40)
            await pilot.pause()
            assert app.query_one("#detail").display
            assert app.query_one("#main").has_class("-side")
            await pilot.resize_terminal(40, 10)
            await pilot.pause()
            assert not app.query_one("#detail").display

    asyncio.run(scenario())


def test_empty_registry_shows_the_hint(
    env: dict[str, str], config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))

    async def scenario() -> None:
        app = app_for({})
        async with app.run_test(size=(100, 20)) as pilot:
            await ready(app, pilot)
            assert app.query_one("#empty").display
            assert not app.query_one("#repos").display
            assert "steersync fleet scan" in str(app.query_one("#empty", Static).render())

    asyncio.run(scenario())


def test_push_needs_no_confirmation(fleet_env: dict[str, Path]) -> None:
    calls: list[tuple[str, str]] = []

    async def scenario() -> None:
        app = app_for(fleet_env, calls)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "p")
            await ready(app, pilot)
            assert len(app.screen_stack) == 1  # no modal was shown
            assert app.view.selected == frozenset()  # cleared after the batch

    asyncio.run(scenario())
    assert ("push", path_of(fleet_env, "ahead")) in calls
    assert all(action == "push" for action, _ in calls)


def test_cursor_row_without_a_selection(fleet_env: dict[str, Path]) -> None:
    calls: list[tuple[str, str]] = []

    async def scenario() -> None:
        app = app_for(fleet_env, calls)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            move_to(app, path_of(fleet_env, "same"))
            await pilot.press("p")  # in sync: nothing to push, one toast says why
            await ready(app, pilot)
            assert calls == []
            move_to(app, path_of(fleet_env, "behind"))
            await pilot.press("space")
            assert app.view.selected == {path_of(fleet_env, "behind")}
            await pilot.press("space", "l")
            await ready(app, pilot)

    asyncio.run(scenario())
    assert calls == [("pull", path_of(fleet_env, "behind"))]


def test_overwrite_asks_once_and_defaults_to_cancel(fleet_env: dict[str, Path]) -> None:
    calls: list[tuple[str, str]] = []

    async def scenario() -> None:
        app = app_for(fleet_env, calls)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "o")
            assert isinstance(app.screen, OverwriteScreen)
            await pilot.press("enter")  # the focused button is Cancel
            assert calls == []
            await pilot.press("o")
            await pilot.press("escape")  # escape cancels too
            assert calls == []
            await pilot.press("o")
            await pilot.click("#overwrite")
            await ready(app, pilot)

    asyncio.run(scenario())
    assert calls == [("overwrite", path_of(fleet_env, "both"))]


def test_one_failure_does_not_stop_the_rest(fleet_env: dict[str, Path]) -> None:  # Review Focus 4
    calls: list[tuple[str, str]] = []
    first: list[str] = []

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        if not first:
            first.append(row.path)
            return done(action, row).model_copy(
                update={
                    "status": "failed",
                    "detail": "git fetch failed (128): authentication failed",
                    "rerun": f"cd {row.path} && steersync pull",
                }
            )
        on_tick(Tick("refresh", 0.5, "receiving objects"))
        return done(action, row)

    async def scenario() -> list[Outcome]:
        app = app_for(fleet_env, calls, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "l")
            await ready(app, pilot)
            table = app.query_one("#repos", DataTable)
            state = table.get_cell(first[0], "state")
            assert str(state).startswith("✗ failed")
            move_to(app, first[0])
            await pilot.pause()
            assert "authentication failed" in str(app.query_one("#detail", Static).render())
            outcomes = list(app.outcomes)
            assert str(app.query_one("#status", Static).render()) == toast_text("pull", outcomes)
            await pilot.press("q")
        assert app.return_value is not None
        return app.return_value

    outcomes = asyncio.run(scenario())
    pullable = {path_of(fleet_env, n) for n in ("behind", "both")}
    assert {path for _, path in calls} == pullable
    assert [o.status for o in outcomes].count("failed") == 1
    assert [o.status for o in outcomes].count("done") == 1


def test_first_quit_skips_the_rest_and_ends_git(  # Review Focus 5
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminated: list[threading.Event | None] = []

    def terminate(stop: threading.Event | None = None) -> int:
        terminated.append(stop)
        return 1

    monkeypatch.setattr(gitops, "terminate_running", terminate)
    started = threading.Event()
    release = threading.Event()

    stops: list[threading.Event | None] = []

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        stops.append(gitops._STOP.get())  # git started here ends with the batch
        started.set()
        release.wait(10)
        return done(action, row)

    async def scenario() -> FleetApp:
        app = app_for(fleet_env, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "l")
            await asyncio.to_thread(started.wait, 10)
            await pilot.press("p")  # disabled while the batch runs
            await pilot.press("q")
            assert len(terminated) == 1
            assert terminated[0] is not None  # only this batch's git, not every git
            assert terminated[0] is stops[0]
            release.set()
            await ready(app, pilot)
            skipped = [run for run in app.view.runs.values() if run.status == "skipped"]
            assert len(skipped) == 1
            assert skipped[0].message == "interrupted"
            assert app.is_running  # the first q only stops the batch
            await pilot.press("q")
        return app

    app = asyncio.run(scenario())
    assert app.return_value is not None
    assert [o.status for o in app.return_value] == ["done", "skipped"]


def test_quit_twice_during_a_batch(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    terminated: list[threading.Event | None] = []

    def terminate(stop: threading.Event | None = None) -> int:
        terminated.append(stop)
        return 1

    monkeypatch.setattr(gitops, "terminate_running", terminate)
    started = threading.Event()
    release = threading.Event()

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        started.set()
        release.wait(10)
        return done(action, row)

    async def scenario() -> None:
        app = app_for(fleet_env, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "l")
            await asyncio.to_thread(started.wait, 10)
            await pilot.press("ctrl+c", "ctrl+c")
            release.set()
        assert not app.is_running

    asyncio.run(scenario())
    assert len(terminated) == 2


def test_total_reaches_one_hundred_without_fractions(
    fleet_env: dict[str, Path],
) -> None:  # Review Focus 3
    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        for phase in ("refresh", "apply"):
            on_tick(Tick(phase, None, ""))
        return done(action, row)

    async def scenario() -> None:
        app = app_for(fleet_env, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("a", "l")
            await ready(app, pilot)
            assert app.query_one("#total", ProgressBar).percentage == 1.0

    asyncio.run(scenario())


def test_rows_move_between_ticks(fleet_env: dict[str, Path]) -> None:
    ticked = threading.Event()
    release = threading.Event()

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        on_tick(Tick("refresh", 0.5, "receiving objects"))
        ticked.set()
        release.wait(10)
        return done(action, row)

    async def scenario() -> None:
        app = app_for(fleet_env, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            move_to(app, path_of(fleet_env, "behind"))
            await pilot.press("l")
            await asyncio.to_thread(ticked.wait, 10)
            await pilot.pause(0.5)  # the timer reads the meter
            run_ = app.view.runs[path_of(fleet_env, "behind")]
            assert run_.status == "running"
            assert run_.shown == pytest.approx(0.3)  # refresh 60 of 100, half done
            assert "receiving objects" in str(app.query_one("#status", Static).render())
            assert app.query_one("#total", ProgressBar).percentage == pytest.approx(0.3)
            release.set()
            await ready(app, pilot)

    asyncio.run(scenario())


def test_keys_for_links_copy_log_help_and_global(fleet_env: dict[str, Path]) -> None:
    opened: list[str] = []
    copied: list[str] = []

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        return done(action, row).model_copy(
            update={"status": "failed", "detail": "no", "rerun": "steersync push"}
        )

    async def scenario() -> None:
        app = app_for(fleet_env, run=run, opened=opened, copied=copied)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            ahead = path_of(fleet_env, "ahead")
            move_to(app, ahead)
            await pilot.press("m", "y")  # neither a merge request nor a failure yet
            assert opened == []
            assert copied == []
            row = next(r for r in app.view.report.repositories if r.path == ahead)
            url = "https://gitlab.example.com/acme/configs/-/merge_requests/9"
            app.view = app.view._replace(
                report=app.view.report.model_copy(
                    update={
                        "repositories": tuple(
                            r.model_copy(update={"merge_request": url}) if r is row else r
                            for r in app.view.report.repositories
                        )
                    }
                )
            )
            await pilot.press("m")
            assert opened == [url]
            await pilot.press("p")
            await ready(app, pilot)
            move_to(app, ahead)
            await pilot.press("y")
            assert copied == ["steersync push"]
            await pilot.press("L")
            assert app.query_one("#log", RichLog).display
            await pilot.press("question_mark")
            assert isinstance(app.screen, TextScreen)
            await pilot.press("escape")
            await pilot.press("g")
            await ready(app, pilot)
            assert any(r.is_global() for r in app.view.report.repositories)
            await pilot.press("r")
            await ready(app, pilot)
            assert app.include_global

    asyncio.run(scenario())


def test_log_records_go_to_the_log_pane(fleet_env: dict[str, Path]) -> None:
    import logging

    before = logging.getLogger().handlers[:]

    async def scenario() -> None:
        app = app_for(fleet_env)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            await pilot.press("L")
            logging.getLogger("steersync.test").warning("central slow")
            await pilot.pause(0.5)
            assert any("central slow" in str(line) for line in app.query_one("#log", RichLog).lines)

    asyncio.run(scenario())
    assert logging.getLogger().handlers == before


def test_collect_failure_is_shown(fleet_env: dict[str, Path]) -> None:
    def broken(include_global: bool) -> fleet.FleetReport:
        raise RuntimeError("registry unreadable")

    async def scenario() -> None:
        app = FleetApp(app_for(fleet_env).deps._replace(collect=broken))
        async with app.run_test(size=(100, 20)) as pilot:
            await ready(app, pilot)
            assert app.query_one("#empty").display

    asyncio.run(scenario())


def test_run_exceptions_become_failures(fleet_env: dict[str, Path]) -> None:
    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        raise RuntimeError("disk on fire")

    async def scenario() -> FleetApp:
        app = app_for(fleet_env, run=run)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            move_to(app, path_of(fleet_env, "ahead"))
            await pilot.press("p")
            await ready(app, pilot)
            await pilot.press("q")
        return app

    app = asyncio.run(scenario())
    assert app.return_value is not None
    assert app.return_value[0].status == "failed"
    assert "disk on fire" in app.return_value[0].detail


def test_bare_fleet_opens_the_application_and_prints_the_summary(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Deps] = []

    def fake_run(deps: Deps) -> list[Outcome]:
        seen.append(deps)
        report = deps.collect(False)
        again = deps.collect(True)
        assert any(r.is_global() for r in again.repositories)
        ahead = next(r for r in report.repositories if r.state == "local-ahead")
        return [
            done("push", ahead, branch="kiro-config/acme/ahead/x"),
            done("push", ahead).model_copy(
                update={"status": "failed", "detail": "rejected", "rerun": "steersync push"}
            ),
        ]

    monkeypatch.setattr(fleet_app, "run", fake_run)
    monkeypatch.setattr("steersync.cli_fleet.ui_mode", lambda *a, **k: "tui")
    result = CliRunner().invoke(main, ["fleet"])
    assert result.exit_code == 5, result.output
    assert "kiro-config/acme/ahead/x" in result.output
    assert "FAILED" in result.stderr
    assert seen[0].include_global is False
    assert seen[0].home == str(Path.home())


def test_a_push_shows_its_merge_request_link(fleet_env: dict[str, Path]) -> None:
    """The link is in the toast, on the status line, first in the detail pane, and u copies
    it; a click on it in the detail pane opens it."""
    url = "https://gitlab.example.com/acme/configs/-/merge_requests/9"
    opened: list[str] = []
    copied: list[str] = []

    def run(action: Action, row: RepoStatus, on_tick: OnTick) -> Outcome:
        return done(action, row, merge_request=url)

    async def scenario() -> None:
        app = app_for(fleet_env, run=run, opened=opened, copied=copied)
        async with app.run_test(size=(140, 30)) as pilot:
            await ready(app, pilot)
            ahead = path_of(fleet_env, "ahead")
            move_to(app, ahead)
            await pilot.press("u")
            assert copied == []  # no merge request yet
            await pilot.press("p")
            await ready(app, pilot)
            status = str(app.query_one("#status", Static).render())
            assert status.startswith("Pushed 1")
            assert url in status
            assert any(url in str(n.message) for n in app._notifications)
            assert any(n.timeout == LINK_TOAST_SECONDS for n in app._notifications)
            row = next(r for r in app.view.report.repositories if r.path == ahead)
            app.view = app.view._replace(
                report=app.view.report.model_copy(
                    update={
                        "repositories": tuple(
                            r.model_copy(update={"merge_request": url, "merge_request_iid": 9})
                            if r is row
                            else r
                            for r in app.view.report.repositories
                        )
                    }
                )
            )
            move_to(app, ahead)
            app._draw_detail()
            await pilot.pause()
            await pilot.press("u")
            assert copied == [url]
            detail = app.query_one("#detail", Static)
            assert url in str(detail.render())
            # Long lines wrap in the pane, so look for the link row by row.
            for y in range(detail.size.height):
                await pilot.click("#detail", offset=(3, y))
                if opened:
                    break
            assert opened == [url]

    asyncio.run(scenario())
