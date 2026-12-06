"""The view model of the fleet application: pure functions from a report to what is shown.

:mod:`steersync.fleet_app` draws every widget from a :class:`View` and these functions; the
plain table of :mod:`steersync.fleet_ui` uses the same cells. Nothing here reads the
terminal, the clock or the disk, so every decision of the interface is tested without one.
Colour never carries meaning on its own: every state is a glyph and a word.
"""

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Literal, NamedTuple

from steersync import fleet
from steersync.fleet import Counts, FleetReport, Outcome, RepoStatus, State

Action = Literal["push", "pull", "overwrite"]
Mode = Literal["tui", "plain"]
Layout = Literal["side", "below", "hidden"]
RunStatus = Literal["queued", "running", "done", "failed", "skipped"]


class RowRun(NamedTuple):
    """What one row is doing in the running batch, or how it ended."""

    status: RunStatus
    shown: float  # 0..1 of this row's run
    message: str


class View(NamedTuple):
    """Everything the application shows, apart from the size of the terminal."""

    report: FleetReport
    selected: frozenset[str] = frozenset()
    query: str = ""
    runs: Mapping[str, RowRun] = MappingProxyType({})


NONE = "·"
GLYPH: Mapping[State, str] = MappingProxyType(
    {
        "error": "✗",
        "diverged": "⇅",
        "local-ahead": "↑",
        "central-ahead": "↓",
        "proposed": "◆",
        "in-sync": "✓",
        "unconfigured": "?",
        "missing": "∅",
    }
)
STYLE: Mapping[State, str] = MappingProxyType(
    {
        "error": "bold red",
        "diverged": "red",
        "local-ahead": "yellow",
        "central-ahead": "cyan",
        "proposed": "blue",
        "in-sync": "green",
        "unconfigured": "dim",
        "missing": "dim",
    }
)
RUN_CELL: Mapping[RunStatus, tuple[str, str]] = MappingProxyType(
    {
        "queued": ("… queued", "dim"),
        "done": ("✓ done", "green"),
        "failed": ("✗ failed", "bold red"),
        "skipped": ("○ skipped", "dim"),
    }
)
ACTIONABLE: frozenset[State] = frozenset({"local-ahead", "central-ahead", "diverged"})
VERBS: Mapping[Action, tuple[str, str]] = MappingProxyType(
    {
        "push": ("Pushing", "Pushed"),
        "pull": ("Pulling", "Pulled"),
        "overwrite": ("Overwriting", "Overwrote"),
    }
)
LOADING = "Reading the central repository…"
IDLE = "Select rows with space or a, then press p to push or l to pull."
EMPTY = "No repositories yet. Run: steersync fleet scan ~/code"
SIDE_MIN_WIDTH = 120
BELOW_MIN_WIDTH = 80
OVERWRITE_LIST_LIMIT = 15
# Key, then what it does; the help screen shows this table.
KEYS: tuple[tuple[str, str], ...] = (
    ("space", "select or clear the row under the cursor"),
    ("a", "select every row to push or pull; again clears the selection"),
    ("p", "push the selected rows, or the cursor row"),
    ("l", "pull the selected rows, or the cursor row; local edits are kept"),
    ("o", "overwrite local edits from central, after a backup (asks once)"),
    ("enter, d", "show or hide the detail pane"),
    ("/", "filter by path or project"),
    ("g", "show or hide ~/.kiro for this session"),
    ("r", "refresh from the central repository"),
    ("m", "open the merge request of the cursor row"),
    ("u", "copy the merge request link of the cursor row"),
    ("y", "copy the rerun command of a failed row"),
    ("L", "show or hide the log"),
    ("?", "this help"),
    ("q, ctrl+c", "quit; while a batch runs, stop it after the current repository"),
)
_FALSE = frozenset({"", "0", "false", "no", "off"})


def short_path(path: str, home: str) -> str:
    """``~/code/app`` instead of the full home directory."""
    return "~" + path[len(home) :] if home and path.startswith(home + "/") else path


def age_text(seconds: float | None) -> str:
    if seconds is None:
        return "unknown age"
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    if seconds < 172_800:
        return f"{seconds / 3600:.0f} h ago"
    return f"{seconds / 86_400:.0f} days ago"


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def rows(view: View) -> tuple[RepoStatus, ...]:
    """The rows to show: those matching the filter (path or project), in report order."""
    query = view.query.strip().casefold()
    if not query:
        return view.report.repositories
    return tuple(
        row
        for row in view.report.repositories
        if query in row.path.casefold() or query in (row.project or "").casefold()
    )


def toggle(view: View, path: str) -> View:
    """Select ``path``, or clear it when it is selected."""
    return view._replace(selected=view.selected ^ {path})


def select_actionable(view: View) -> View:
    """Select every shown row with something to push or pull (never ``~/.kiro``); when
    exactly those are selected already, clear the selection."""
    wanted = frozenset(
        row.path for row in rows(view) if row.state in ACTIONABLE and not row.is_global()
    )
    return view._replace(selected=frozenset() if view.selected == wanted else wanted)


def reason(row: RepoStatus, action: Action) -> str | None:
    """Why ``row`` cannot take part in ``action`` (None: it can)."""
    if action == "push":
        return fleet.push_reason(row)
    why = fleet.pull_reason(row)
    if action == "overwrite" and why is None and not row.conflicts:
        return "no local edits to overwrite"
    return why


def targets(view: View, action: Action, cursor: str | None) -> tuple[RepoStatus, ...]:
    """The selected rows that can take part; with no selection, the cursor row if it can."""
    if view.selected:
        chosen = [row for row in view.report.repositories if row.path in view.selected]
    else:
        chosen = [row for row in view.report.repositories if row.path == cursor]
    return tuple(row for row in chosen if reason(row, action) is None)


def refusals(view: View, action: Action, cursor: str | None, home: str) -> str | None:
    """One line naming the rows that cannot take part and why, or None when all can."""
    if view.selected:
        chosen = [row for row in view.report.repositories if row.path in view.selected]
    else:
        chosen = [row for row in view.report.repositories if row.path == cursor]
    names = [
        f"{short_path(row.path, home)} ({why})"
        for row in chosen
        if (why := reason(row, action)) is not None
    ]
    if not names:
        return None
    return f"Not {VERBS[action][0].lower()}: " + "; ".join(names)


def state_cell(row: RepoStatus) -> tuple[str, str]:
    """The state as a glyph and a word, and its style."""
    text = f"{GLYPH[row.state]} {row.state}" + (" (offline)" if row.offline else "")
    return text, STYLE[row.state]


def count_cell(counts: Counts) -> str:
    return counts.render() if counts.any() else NONE


def pull_cell(row: RepoStatus) -> str:
    """What a pull brings, and how many files changed on both sides."""
    both = f"{len(row.conflicts)} both" if row.conflicts else ""
    if not row.pull.any():
        return both or NONE
    return f"{row.pull.render()}, {both}" if both else row.pull.render()


def proposal_cell(row: RepoStatus) -> str:
    """``!9`` for the merge request of this content, else ``8 open`` proposals, else nothing."""
    if row.merge_request_iid is not None:
        return f"!{row.merge_request_iid}"
    if row.proposals:
        return f"{len(row.proposals)} open"
    return ""


def bar_text(fraction: float, width: int = 12) -> str:
    """A text bar and its percentage: ``━━━━━━━╸──── 62%``."""
    value = max(0.0, min(1.0, fraction))
    filled = value * width
    whole = int(filled)
    head = "╸" if whole < width and filled > whole else ""
    rest = width - whole - len(head)
    return f"{'━' * whole}{head}{'─' * rest} {round(value * 100)}%"


def run_cell(run: RowRun) -> tuple[str, str]:
    """The State cell of a row in a batch: its own bar while it runs."""
    if run.status == "running":
        return bar_text(run.shown), "bold"
    return RUN_CELL[run.status]


def table_cells(view: View, row: RepoStatus, home: str) -> tuple[tuple[str, str], ...]:
    """The cells of one row of the application's table, each with its style."""
    mark = "●" if row.path in view.selected else " "
    path = f"{row.path} (global)" if row.is_global() else short_path(row.path, home)
    run = view.runs.get(row.path)
    state = run_cell(run) if run is not None else state_cell(row)
    if row.state in {"error", "missing", "unconfigured"}:
        return ((mark, "bold"), (path, ""), state, ("", ""), ("", ""), ("", ""))
    return (
        (mark, "bold"),
        (path, ""),
        state,
        (count_cell(row.push), ""),
        (pull_cell(row), ""),
        (proposal_cell(row), ""),
    )


TABLE_HEADINGS = ("", "Repository", "State", "Push", "Pull", "Proposal")


def headline(view: View) -> str:
    """``3 repositories · 1 needs attention · 1 selected``, and the filter when one is set."""
    count = sum(not row.is_global() for row in view.report.repositories)
    attention = view.report.needing_attention()
    parts = [
        _plural(count, "repository", "repositories"),
        f"{attention} {'needs' if attention == 1 else 'need'} attention",
    ]
    if view.selected:
        parts.append(f"{len(view.selected)} selected")
    if view.query.strip():
        parts.append(f"filter {view.query.strip()!r}: {len(rows(view))} shown")
    return " · ".join(parts)


def title_line(report: FleetReport, version: str) -> str:
    """The first line: version and every central repository with its commit and age."""
    parts = [f"steersync fleet {version}"]
    for remote in report.remotes:
        if remote.error:
            parts.append(f"central {remote.url}: {remote.error}")
            continue
        state = "offline, cached copy" if remote.offline else "refreshed"
        commit = (remote.commit or "?")[:8]
        parts.append(
            f"central {remote.url} @ {commit}   {state} {age_text(remote.cache_age_seconds)}"
        )
    return "   ".join(parts)


def _files(row: RepoStatus) -> list[str]:
    lines: list[str] = []
    by_collection: dict[str, list[str]] = {}
    for change in row.files:
        mark = {"push": "push", "pull": "pull", "conflict": "both"}[change.direction]
        by_collection.setdefault(change.collection, []).append(
            f"  {mark} {change.kind:<6} {change.path}"
        )
    for name in sorted(by_collection):
        lines.extend([name, *by_collection[name]])
    return lines


def _amounts(row: RepoStatus) -> str:
    push = sum(row.push)
    pull = sum(row.pull)
    text = (
        f"{_plural(push, 'file', 'files') if push else 'none'} to push, "
        f"{_plural(pull, 'file', 'files') if pull else 'none'} to pull"
    )
    if row.conflicts:
        text += f", {len(row.conflicts)} changed on both sides"
    return text


def detail_lines(
    row: RepoStatus, home: str, *, run: RowRun | None = None, limit: int = 200
) -> list[str]:
    """The detail pane of one row: what differs, file by file, and what to do about it."""
    lines = [short_path(row.path, home), row.project or "no project"]
    if run is not None and run.status == "failed":
        lines.extend(["", f"✗ failed: {run.message}", "y copies the rerun command"])
    if row.error:
        lines.extend(["", row.error])
    if row.state not in {"error", "missing", "unconfigured"}:
        lines.append(_amounts(row))
    if row.offline:
        lines.append("offline: cached copy, push and pull are disabled")
    if row.merge_request:  # near the top, so a long file list never hides it
        iid = f" !{row.merge_request_iid}" if row.merge_request_iid is not None else ""
        lines.extend(["", f"merge request{iid} (m opens, u copies)", row.merge_request])
    elif row.proposals:
        lines.extend(["", f"{_plural(len(row.proposals), 'open proposal', 'open proposals')}"])
    files = _files(row)
    if files:
        lines.append("")
        lines.extend(files)
    if len(lines) > limit:
        hidden = len(lines) - limit + 1
        lines = [*lines[: limit - 1], f"and {hidden} more"]
    return lines


def layout(width: int) -> Layout:
    """Where the detail pane goes: beside the table, below it, or nowhere."""
    if width >= SIDE_MIN_WIDTH:
        return "side"
    if width >= BELOW_MIN_WIDTH:
        return "below"
    return "hidden"


def _true(value: str | None) -> bool:
    return value is not None and value.strip().casefold() not in _FALSE


def ui_mode(
    configured: str,
    *,
    stdin_tty: bool,
    stdout_tty: bool,
    plain_flag: bool,
    env: Mapping[str, str],
) -> Mode:
    """The full screen application only on a real, capable, interactive terminal."""
    term = env.get("TERM", "").strip()
    if (
        plain_flag
        or configured == "plain"
        or not (stdin_tty and stdout_tty)
        or term in {"", "dumb"}
        or _true(env.get("CI"))
        or _true(env.get("STEERSYNC_PLAIN"))
    ):
        return "plain"
    return "tui"


# --- batches ---------------------------------------------------------------------------------


def with_run(view: View, path: str, run: RowRun) -> View:
    return view._replace(runs=MappingProxyType({**view.runs, path: run}))


def after_batch(view: View, report: FleetReport) -> View:
    """The view on a fresh report: failed and skipped rows keep their run, the rest show
    their new state, and the selection is cleared."""
    kept = {path: run for path, run in view.runs.items() if run.status in {"failed", "skipped"}}
    return view._replace(report=report, selected=frozenset(), runs=MappingProxyType(kept))


def _outcome_action(action: Action) -> Literal["push", "pull"]:
    return "push" if action == "push" else "pull"


def skipped_outcomes(action: Action, rows_: Sequence[RepoStatus]) -> list[Outcome]:
    """The rows a stopped batch never started."""
    return [
        Outcome(
            path=row.path,
            project=row.project,
            action=_outcome_action(action),
            status="skipped",
            detail="interrupted",
        )
        for row in rows_
    ]


def failed_outcome(action: Action, row: RepoStatus, detail: str) -> Outcome:
    return Outcome(
        path=row.path,
        project=row.project,
        action=_outcome_action(action),
        status="failed",
        detail=detail,
    )


def total_fraction(view: View, paths: Sequence[str]) -> float:
    """The whole batch: the mean of its rows, a finished row counting as complete."""
    if not paths:
        return 0.0
    done = {"done", "failed", "skipped"}
    total = 0.0
    for path in paths:
        run = view.runs.get(path)
        if run is not None:
            total += 1.0 if run.status in done else max(0.0, min(1.0, run.shown))
    return total / len(paths)


_OUTCOME_RUN: Mapping[str, RunStatus] = MappingProxyType(
    {"done": "done", "dry-run": "done", "failed": "failed", "skipped": "skipped"}
)


def outcome_run(outcome: Outcome) -> RowRun:
    status: RunStatus = _OUTCOME_RUN[outcome.status]
    return RowRun(status, 1.0, outcome.detail)


def toast_text(action: Action, outcomes: Sequence[Outcome]) -> str:
    """``Pushed 4 · failed 1``; skipped rows are counted when there are any."""
    done = sum(o.status in {"done", "dry-run"} for o in outcomes)
    parts = [f"{VERBS[action][1]} {done}"]
    failed = sum(o.status == "failed" for o in outcomes)
    skipped = sum(o.status == "skipped" for o in outcomes)
    if failed:
        parts.append(f"failed {failed}")
    if skipped:
        parts.append(f"skipped {skipped}")
    return " · ".join(parts)


def merge_request_links(outcomes: Sequence[Outcome]) -> list[str]:
    """``app: https://.../merge_requests/9`` for every push that opened or updated one."""
    return [
        f"{o.path.rstrip('/').rsplit('/', 1)[-1] or o.path}: {o.merge_request}"
        for o in outcomes
        if o.merge_request and o.status == "done"
    ]


def status_text(action: Action, index: int, count: int, row: RepoStatus, message: str) -> str:
    """The bottom line while a batch runs: ``Pushing 1 of 3  app: writing objects``."""
    name = "~/.kiro" if row.is_global() else row.path.rstrip("/").rsplit("/", 1)[-1]
    tail = f"{name}: {message}" if message else name
    return f"{VERBS[action][0]} {index} of {count}  {tail}"


def overwrite_lines(rows_: Sequence[RepoStatus], home: str) -> list[str]:
    """The files an overwrite replaces, at most :data:`OVERWRITE_LIST_LIMIT` of them."""
    names = [
        f"{short_path(row.path, home)}: {conflict}" for row in rows_ for conflict in row.conflicts
    ]
    if len(names) <= OVERWRITE_LIST_LIMIT:
        return names
    return [*names[:OVERWRITE_LIST_LIMIT], f"and {len(names) - OVERWRITE_LIST_LIMIT} more"]


OVERWRITE_NOTE = "A backup is taken first. Undo with: steersync restore <backup id>"
