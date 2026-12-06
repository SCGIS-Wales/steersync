"""The full screen ``steersync fleet`` application (Textual).

The only module that subclasses Textual classes. They hold no logic: every decision (what a
cell says, which rows an action takes, where the detail pane goes, what the toast says) is a
function in :mod:`steersync.fleet_view` or :mod:`steersync.progress`. Everything the
application does to the outside world goes through :class:`Deps`, so the tests run it with
real repositories and scripted actions.

Threads: collecting the report and running a batch happen in thread workers. A worker
never touches a widget; it hands each result to the event loop with
``call_soon_threadsafe``, which never blocks, so a worker cannot hang on an application
that is closing. Progress ticks only update a meter under a lock; a timer on the event loop
reads the meters five times a second, so phases that git does not measure still move.
"""

import asyncio
import logging
import logging.handlers
import queue
import threading
import time
from collections.abc import Callable, Sequence
from typing import ClassVar, NamedTuple

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, Vertical
from textual.content import Content
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.style import Style
from textual.widgets import Button, DataTable, Footer, Input, ProgressBar, RichLog, Static

from steersync import fleet_view, gitops
from steersync.config import UiConfig
from steersync.fleet import FleetReport, Outcome, RepoStatus
from steersync.fleet_view import Action, RowRun, View
from steersync.progress import Meter, OnTick, Tick, advance, read

log = logging.getLogger(__name__)

REFRESH_SECONDS = 0.2
COLUMN_KEYS = ("mark", "repository", "state", "push", "pull", "proposal")
LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"
DEFAULT_TOAST_SECONDS = 5
LINK_TOAST_SECONDS = 20  # long enough to read, click or copy a merge request link
# A click on the link in the detail pane opens it, as m does.
LINK_STYLE = Style(underline=True, bold=True) + Style.from_meta({"@click": "app.merge_request"})


class Deps(NamedTuple):
    """Everything the application needs from the outside world."""

    collect: Callable[[bool], FleetReport]  # include_global -> a fresh report
    run: Callable[[Action, RepoStatus, OnTick], Outcome]
    open_url: Callable[[str], object]
    copy: Callable[[str], None] | None  # None: the terminal clipboard (OSC 52)
    version: str
    home: str
    ui: UiConfig
    include_global: bool


class Batch(NamedTuple):
    action: Action
    paths: tuple[str, ...]
    stop: threading.Event


class TextScreen(ModalScreen[None]):
    """Lines of text over the application (help, or details on a narrow terminal)."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q,enter,d,question_mark", "dismiss", "close"),
    ]

    def __init__(self, lines: Sequence[str]) -> None:
        super().__init__()
        self._lines = list(lines)

    def compose(self) -> ComposeResult:
        yield Static("\n".join(self._lines), id="text", markup=False)


class OverwriteScreen(ModalScreen[bool]):
    """The one question of the application: replace local edits after a backup."""

    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "cancel", "cancel")]

    def __init__(self, lines: Sequence[str]) -> None:
        super().__init__()
        self._lines = list(lines)

    def compose(self) -> ComposeResult:
        with Vertical(id="question"):
            yield Static("Overwrite these local edits with the central versions?")
            yield Static("\n".join(self._lines), id="files", markup=False)
            yield Static(fleet_view.OVERWRITE_NOTE, markup=False)
            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel", variant="primary")
                yield Button("Overwrite", id="overwrite", variant="error")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "overwrite")

    def action_cancel(self) -> None:
        self.dismiss(False)


class FleetApp(App[list[Outcome]]):
    """``steersync fleet`` on a terminal; exits with the outcomes of the session."""

    CSS_PATH = "resources/fleet.tcss"
    TITLE = "steersync fleet"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "toggle_row", "select"),
        Binding("a", "select_all", "all"),
        Binding("p", "push", "push"),
        Binding("l", "pull", "pull"),
        Binding("o", "overwrite", "overwrite"),
        Binding("d", "details", "details"),
        Binding("slash", "filter", "filter", key_display="/"),
        Binding("g", "global", "global"),
        Binding("r", "refresh", "refresh"),
        Binding("m", "merge_request", "open MR"),
        Binding("u", "copy_merge_request", "copy MR link", show=False),
        Binding("y", "copy_rerun", "copy rerun", show=False),
        Binding("L", "log", "log", show=False),
        Binding("question_mark", "help", "help", key_display="?"),
        Binding("q", "stop_or_quit", "quit"),
        Binding("ctrl+c", "stop_or_quit", "quit", show=False, priority=True),
        Binding("escape", "close_filter", "close filter", show=False),
    ]
    BUSY: ClassVar[frozenset[str]] = frozenset({"push", "pull", "overwrite", "refresh", "global"})

    def __init__(self, deps: Deps) -> None:
        super().__init__()
        self.deps = deps
        self.view = View(FleetReport(remotes=(), repositories=()))
        self.include_global = deps.include_global
        self.outcomes: list[Outcome] = []
        self.batch: Batch | None = None
        self.loaded = False
        self.detail_open = True
        self.width = 0  # of the terminal, as the last resize said
        self._meters: dict[str, Meter] = {}
        self._meters_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._log_queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        self._saved_handlers: list[logging.Handler] = []

    # --- layout ------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static("", id="title", markup=False)
        yield Static("", id="headline", markup=False)
        with Container(id="main"):
            yield DataTable(id="repos", cursor_type="row", zebra_stripes=True)
            yield Static(fleet_view.LOADING, id="empty", markup=False)
            yield Static("", id="detail", markup=False)
        yield Input(placeholder="filter by path or project", id="filter")
        yield RichLog(id="log", markup=False, highlight=False, wrap=True)
        with Horizontal(id="progress"):
            yield Static(fleet_view.IDLE, id="status", markup=False)
            yield ProgressBar(total=1.0, id="total", show_eta=True)
        yield Footer()

    def on_mount(self) -> None:
        self._loop = asyncio.get_running_loop()
        root = logging.getLogger()
        self._saved_handlers = root.handlers[:]
        handler = logging.handlers.QueueHandler(self._log_queue)
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        root.handlers = [handler]
        if self.deps.ui.theme in self.available_themes:
            self.theme = self.deps.ui.theme
        table = self.query_one("#repos", DataTable)
        for key, heading in zip(COLUMN_KEYS, fleet_view.TABLE_HEADINGS, strict=True):
            table.add_column(heading, key=key)
        self.query_one("#filter", Input).display = False
        self.query_one("#log", RichLog).display = False
        self._apply_layout(self.size.width)
        self.set_interval(REFRESH_SECONDS, self._on_timer)
        self._collect()

    def on_unmount(self) -> None:
        logging.getLogger().handlers = self._saved_handlers

    def on_resize(self, event: events.Resize) -> None:
        self._apply_layout(event.size.width)

    def _apply_layout(self, width: int) -> None:
        self.width = width
        main = self.query_one("#main")
        place = fleet_view.layout(width)
        main.set_class(place == "side", "-side")
        main.set_class(place == "below", "-below")
        self._show_detail()

    def _show_detail(self) -> None:
        shown = fleet_view.layout(self.width) != "hidden" and self.detail_open
        self.query_one("#detail").display = (
            shown and self.loaded and bool(self.view.report.repositories)
        )

    # --- drawing -----------------------------------------------------------------------------

    def _cursor(self) -> str | None:
        table = self.query_one("#repos", DataTable)
        if not table.row_count:
            return None
        key = table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
        return str(key) if key is not None else None

    def _cursor_row(self) -> RepoStatus | None:
        path = self._cursor()
        return next((r for r in self.view.report.repositories if r.path == path), None)

    def _draw(self) -> None:
        self.query_one("#title", Static).update(
            fleet_view.title_line(self.view.report, self.deps.version)
        )
        self.query_one("#headline", Static).update(fleet_view.headline(self.view))
        table = self.query_one("#repos", DataTable)
        empty = self.query_one("#empty", Static)
        has_rows = bool(self.view.report.repositories)
        table.display = self.loaded and has_rows
        empty.display = not table.display
        empty.update(fleet_view.EMPTY if self.loaded else fleet_view.LOADING)
        shown = fleet_view.rows(self.view)
        keys = [str(row.key.value) for row in table.rows.values()]
        if keys != [row.path for row in shown]:
            cursor = self._cursor()
            table.clear()
            for row in shown:
                table.add_row(*self._cells(row), key=row.path)
            paths = [row.path for row in shown]
            if cursor in paths:
                table.move_cursor(row=paths.index(cursor))
        else:
            for row in shown:
                for key, cell in zip(COLUMN_KEYS, self._cells(row), strict=True):
                    table.update_cell(row.path, key, cell)
        self._draw_detail()
        self._show_detail()

    def _cells(self, row: RepoStatus) -> list[Text]:
        return [
            Text(text, style=style)
            for text, style in fleet_view.table_cells(self.view, row, self.deps.home)
        ]

    def _detail(self) -> list[str]:
        row = self._cursor_row()
        if row is None:
            return []
        return fleet_view.detail_lines(row, self.deps.home, run=self.view.runs.get(row.path))

    def _draw_detail(self) -> None:
        row = self._cursor_row()
        link = row.merge_request if row is not None else None
        lines = [
            Content(line).stylize(LINK_STYLE) if link and line == link else Content(line)
            for line in self._detail()
        ]
        self.query_one("#detail", Static).update(Content("\n").join(lines))

    def on_data_table_row_highlighted(self) -> None:
        self._draw_detail()

    def on_data_table_row_selected(self) -> None:
        self.action_details()

    # --- the report --------------------------------------------------------------------------

    def _post(self, callback: Callable[..., None], *args: object) -> None:
        """Run ``callback`` on the event loop, from a worker thread, without waiting."""
        if self._loop is None:  # pragma: no cover - workers start after mount
            return
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:  # the application closed while the worker ran
            log.debug("application closed; result dropped")

    def _collect(self) -> None:
        include_global = self.include_global

        def work() -> None:
            try:
                report = self.deps.collect(include_global)
            except Exception as exc:
                log.debug("collect failed", exc_info=True)
                self._post(self._collect_failed, f"{type(exc).__name__}: {exc}")
                return
            self._post(self._collected, report)

        self.run_worker(work, thread=True, group="collect", exclusive=True)

    def _collected(self, report: FleetReport) -> None:
        self.loaded = True
        self.view = self.view._replace(report=report)
        self._draw()
        if not self.query_one("#filter", Input).display:
            self.query_one("#repos", DataTable).focus()

    def _collect_failed(self, message: str) -> None:
        self.loaded = True
        self.notify(message, title="Could not read the repositories", severity="error")
        self._draw()

    # --- batches -----------------------------------------------------------------------------

    def _start(self, action: Action) -> None:
        cursor = self._cursor()
        chosen = fleet_view.targets(self.view, action, cursor)
        refused = fleet_view.refusals(self.view, action, cursor, self.deps.home)
        if refused:
            self.notify(refused, severity="warning")
        if not chosen:
            if not refused:
                self.notify(f"Nothing to {action}", severity="information")
            return
        if action == "overwrite":
            lines = fleet_view.overwrite_lines(chosen, self.deps.home)

            def answered(overwrite: bool | None) -> None:
                if overwrite:
                    self._run_batch(action, chosen)

            self.push_screen(OverwriteScreen(lines), answered)
            return
        self._run_batch(action, chosen)

    def _run_batch(self, action: Action, rows: tuple[RepoStatus, ...]) -> None:
        batch = Batch(action, tuple(row.path for row in rows), threading.Event())
        self.batch = batch
        for path in batch.paths:
            self.view = fleet_view.with_run(self.view, path, RowRun("queued", 0.0, ""))
        self.query_one("#total", ProgressBar).update(total=1.0, progress=0.0)
        self._draw()
        include_global = self.include_global

        def work() -> None:
            outcomes: list[Outcome] = []
            for index, row in enumerate(rows):
                if batch.stop.is_set():
                    skipped = fleet_view.skipped_outcomes(action, rows[index:])
                    outcomes.extend(skipped)
                    self._post(self._skipped, skipped)
                    break
                self._post(self._row_started, index + 1, row)
                try:
                    # Inside the batch's stoppable call: q ends only this batch's git.
                    with gitops.stoppable(batch.stop):
                        outcome = self.deps.run(action, row, self._ticker(row.path))
                except Exception as exc:
                    log.debug("unexpected failure for %s", row.path, exc_info=True)
                    outcome = fleet_view.failed_outcome(action, row, f"{type(exc).__name__}: {exc}")
                outcomes.append(outcome)
                self._post(self._row_finished, outcome)
            try:
                report: FleetReport | None = self.deps.collect(include_global)
            except Exception:
                log.debug("collect after the batch failed", exc_info=True)
                report = None
            self._post(self._batch_finished, outcomes, report)

        self.run_worker(work, thread=True, group="batch")

    def _ticker(self, path: str) -> OnTick:
        def on_tick(tick: Tick) -> None:
            with self._meters_lock:
                self._meters[path] = advance(self._meters.get(path), tick, time.monotonic())

        return on_tick

    def _weights(self, action: Action) -> dict[str, float]:
        weights = self.deps.ui.progress.weights
        return dict((weights.push if action == "push" else weights.pull).items())

    def _row_started(self, index: int, row: RepoStatus) -> None:
        batch = self.batch
        if batch is None:  # pragma: no cover - a batch is running
            return
        self.view = fleet_view.with_run(self.view, row.path, RowRun("running", 0.0, ""))
        self.query_one("#status", Static).update(
            fleet_view.status_text(batch.action, index, len(batch.paths), row, "")
        )
        self._draw()

    def _row_finished(self, outcome: Outcome) -> None:
        with self._meters_lock:
            self._meters.pop(outcome.path, None)
        self.outcomes.append(outcome)
        self.view = fleet_view.with_run(self.view, outcome.path, fleet_view.outcome_run(outcome))
        self._draw_total()
        self._draw()

    def _skipped(self, outcomes: Sequence[Outcome]) -> None:
        self.outcomes.extend(outcomes)
        for outcome in outcomes:
            self.view = fleet_view.with_run(
                self.view, outcome.path, RowRun("skipped", 0.0, outcome.detail)
            )
        self._draw()

    def _batch_finished(self, outcomes: Sequence[Outcome], report: FleetReport | None) -> None:
        batch = self.batch
        if batch is None:  # pragma: no cover - a batch is running
            return
        self._draw_total()
        self.batch = None
        text = fleet_view.toast_text(batch.action, outcomes)
        failed = any(o.status == "failed" for o in outcomes)
        links = fleet_view.merge_request_links(outcomes)
        # The links stay in the toast long enough to read and on the status line until the
        # next action; the detail pane, m (open) and u (copy) keep them after that.
        self.notify(
            "\n".join([text, *links]),
            severity="error" if failed else "information",
            timeout=LINK_TOAST_SECONDS if links else DEFAULT_TOAST_SECONDS,
        )
        self.query_one("#status", Static).update("  ".join([text, *links]))
        self.view = fleet_view.after_batch(self.view, report or self.view.report)
        self.refresh_bindings()
        self._draw()

    def _draw_total(self) -> None:
        batch = self.batch
        if batch is not None:
            fraction = fleet_view.total_fraction(self.view, batch.paths)
            self.query_one("#total", ProgressBar).update(progress=fraction)

    def _on_timer(self) -> None:
        while True:
            try:
                record = self._log_queue.get_nowait()
            except queue.Empty:
                break
            self.query_one("#log", RichLog).write(record.getMessage())
        batch = self.batch
        if batch is None:
            return
        now = time.monotonic()
        weights = self._weights(batch.action)
        expected: dict[str, float] = dict(self.deps.ui.progress.expected_seconds.items())
        with self._meters_lock:
            meters = {path: read(m, now, weights, expected) for path, m in self._meters.items()}
            self._meters.update(meters)
        for path, meter in meters.items():
            self.view = fleet_view.with_run(
                self.view, path, RowRun("running", meter.shown, meter.message)
            )
            row = next((r for r in self.view.report.repositories if r.path == path), None)
            if row is not None:
                index = batch.paths.index(path) + 1
                self.query_one("#status", Static).update(
                    fleet_view.status_text(
                        batch.action, index, len(batch.paths), row, meter.message
                    )
                )
        if meters:
            self._draw_total()
            self._draw()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        del parameters
        if self.batch is not None and action in self.BUSY:
            return None  # shown, but disabled while a batch runs
        return True

    # --- actions -----------------------------------------------------------------------------

    def action_toggle_row(self) -> None:
        cursor = self._cursor()
        if cursor is not None:
            self.view = fleet_view.toggle(self.view, cursor)
            self._draw()

    def action_select_all(self) -> None:
        self.view = fleet_view.select_actionable(self.view)
        self._draw()

    def action_push(self) -> None:
        self._start("push")

    def action_pull(self) -> None:
        self._start("pull")

    def action_overwrite(self) -> None:
        self._start("overwrite")

    def action_details(self) -> None:
        if fleet_view.layout(self.width) == "hidden":
            lines = self._detail()
            if lines:
                self.push_screen(TextScreen(lines))
            return
        self.detail_open = not self.detail_open
        self._show_detail()

    def action_filter(self) -> None:
        field = self.query_one("#filter", Input)
        field.display = True
        field.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.view = self.view._replace(query=event.value)
        self._draw()

    def on_input_submitted(self) -> None:
        self._close_filter(clear=False)

    def action_close_filter(self) -> None:
        self._close_filter(clear=True)

    def _close_filter(self, *, clear: bool) -> None:
        field = self.query_one("#filter", Input)
        if clear:
            field.value = ""
        field.display = False
        self.query_one("#repos", DataTable).focus()

    def action_global(self) -> None:
        self.include_global = not self.include_global
        self.notify("~/.kiro shown" if self.include_global else "~/.kiro hidden")
        self._collect()

    def action_refresh(self) -> None:
        self._collect()

    def action_merge_request(self) -> None:
        row = self._cursor_row()
        if row is None or not row.merge_request:
            self.notify("No merge request for this row", severity="warning")
            return
        self.deps.open_url(row.merge_request)

    def action_copy_merge_request(self) -> None:
        row = self._cursor_row()
        if row is None or not row.merge_request:
            self.notify("No merge request for this row", severity="warning")
            return
        self._copy(row.merge_request)

    def _copy(self, text: str) -> None:
        if self.deps.copy is None:
            self.copy_to_clipboard(text)
        else:
            self.deps.copy(text)
        self.notify(f"Copied: {text}")

    def action_copy_rerun(self) -> None:
        row = self._cursor_row()
        rerun = next(
            (o.rerun for o in reversed(self.outcomes) if row and o.path == row.path and o.rerun),
            None,
        )
        if rerun is None:
            self.notify("No rerun command for this row", severity="warning")
            return
        self._copy(rerun)

    def action_log(self) -> None:
        pane = self.query_one("#log", RichLog)
        pane.display = not pane.display

    def action_help(self) -> None:
        width = max(len(key) for key, _ in fleet_view.KEYS)
        self.push_screen(TextScreen([f"{key:<{width}}  {what}" for key, what in fleet_view.KEYS]))

    def action_stop_or_quit(self) -> None:
        batch = self.batch
        if batch is not None and not batch.stop.is_set():
            batch.stop.set()
            gitops.terminate_running(batch.stop)
            self.notify("Stopping: the rest are skipped. q again quits.", severity="warning")
            return
        if batch is not None:
            gitops.terminate_running(batch.stop)
        self.exit(self.outcomes)


def run(deps: Deps) -> list[Outcome]:
    """Run the application on the terminal; returns the outcomes of the session."""
    app = FleetApp(deps)
    app.run()
    return app.return_value or []
