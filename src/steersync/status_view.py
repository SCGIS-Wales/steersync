"""The text of ``steersync status``: a summary per collection and the next step.

Pure functions over :class:`steersync.fleet.RepoStatus`; only :func:`render_status` writes,
and only to the console it is given. File names and proposal branch names appear with
``verbose`` only. Colour never carries meaning on its own: every state is a glyph and a word.
With a GitLab token the merge requests of the proposals are listed too ("!123 merged 2 hours
ago"), so "was my change merged?" has an answer.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import NamedTuple

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from steersync.fleet import Counts, RemoteStatus, RepoStatus, State
from steersync.fleet_view import GLYPH as GLYPHS
from steersync.fleet_view import STYLE as STYLES
from steersync.gitlab import MergeRequestState
from steersync.lint import LintReport

NONE = "·"
NEXT_STEPS: dict[State, str] = {
    "local-ahead": "steersync push",
    "central-ahead": "steersync pull",
    "diverged": "steersync pull, then compare the files marked both",
    "proposed": "get the merge request reviewed",
    "in-sync": "nothing to do",
    "error": "steersync doctor",
    "unconfigured": "steersync setup",
    "missing": "steersync fleet prune",
}
BROKEN: frozenset[State] = frozenset({"error", "unconfigured", "missing"})
MR_WORDS = {"opened": "open", "merged": "merged", "closed": "closed"}


class CollectionRow(NamedTuple):
    collection: str
    push: Counts
    pull: Counts
    both: int


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def _cell(counts: Counts) -> str:
    return counts.render() if counts.any() else NONE


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown age"
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    if seconds < 172_800:
        return f"{seconds / 3600:.0f} h ago"
    return f"{seconds / 86_400:.0f} days ago"


def collection_rows(row: RepoStatus) -> list[CollectionRow]:
    """One row per collection with something to push, to pull or changed on both sides."""
    tallies: dict[str, list[int]] = {}
    slots = {"add": 0, "update": 1, "delete": 2}
    for change in row.files:
        tally = tallies.setdefault(change.collection, [0] * 7)
        if change.direction == "conflict":
            tally[6] += 1
        else:
            tally[slots[change.kind] + (0 if change.direction == "push" else 3)] += 1
    return [
        CollectionRow(name, Counts(*t[0:3]), Counts(*t[3:6]), t[6])
        for name, t in sorted(tallies.items())
    ]


def _ago(when: datetime | None, now: datetime) -> str:
    if when is None:
        return ""
    seconds = max(0.0, (now - when).total_seconds())
    if seconds < 90:
        return " just now"
    if seconds < 5400:
        return f" {_plural(round(seconds / 60), 'minute')} ago"
    if seconds < 172_800:
        return f" {_plural(round(seconds / 3600), 'hour')} ago"
    return f" {_plural(round(seconds / 86_400), 'day')} ago"


def merge_request_lines(
    merge_requests: Sequence[MergeRequestState], now: datetime, *, verbose: bool
) -> list[str]:
    """One line per merge request: ``!123 open``, ``!123 merged 2 hours ago``."""
    lines: list[str] = []
    for mr in merge_requests:
        word = MR_WORDS.get(mr.state, mr.state)
        ago = "" if mr.state == "opened" else _ago(mr.changed_at, now)
        branch = f"  {mr.source_branch}" if verbose else ""
        lines.append(f"!{mr.iid} {word}{ago}{branch}")
    return lines


def next_step(
    row: RepoStatus, lint_errors: int, merge_requests: Sequence[MergeRequestState] = ()
) -> str:
    """The one command (or action) that moves this repository forward.

    A merged proposal with nothing else open means the change is central now: pull it
    (unless the repository is already in sync).
    """
    if lint_errors:
        return "steersync lint --fix"
    if row.state not in BROKEN and merge_requests:
        opened = [mr for mr in merge_requests if mr.state == "opened"]
        if opened:
            if row.state == "proposed":
                refs = ", ".join(f"!{mr.iid}" for mr in opened)
                return f"get the merge request reviewed ({refs})"
        elif row.state != "in-sync" and any(mr.state == "merged" for mr in merge_requests):
            return "steersync pull"
    return NEXT_STEPS[row.state]


def _heading(row: RepoStatus, remote: RemoteStatus | None) -> list[Text]:
    kind, name = ("global", row.path) if row.is_global() else ("project", row.project or row.path)
    project = Text(f"{kind:<8} {name}   ")
    project.append(f"{GLYPHS[row.state]} {row.state}", style=STYLES[row.state])
    if remote is None:
        return [project]
    freshness = "offline, cached copy" if remote.offline else "refreshed"
    commit = (remote.commit or "?")[:8]
    age = _age(remote.cache_age_seconds)
    lines = [Text(f"central  {remote.url} @ {commit} ({freshness} {age})")]
    if remote.upgrade_needed:
        lines.append(Text(f"upgrade  {remote.upgrade_needed}", style="bold yellow"))
    return [*lines, project]


def _table(rows: list[CollectionRow]) -> Table:
    grid = Table(box=box.SIMPLE_HEAD, show_edge=False, header_style="bold")
    grid.add_column("Collection")
    grid.add_column("To push", justify="right")
    grid.add_column("To pull", justify="right")
    grid.add_column("Both changed", justify="right")
    for item in rows:
        both = str(item.both) if item.both else NONE
        grid.add_row(item.collection, _cell(item.push), _cell(item.pull), both)
    return grid


def _files(row: RepoStatus) -> list[str]:
    lines: list[str] = []
    for collection in sorted({change.collection for change in row.files}):
        lines.append(collection)
        for change in row.files:
            if change.collection == collection:
                conflict = change.direction == "conflict"
                label = "both" if conflict else f"{change.direction} {change.kind}"
                lines.append(f"  {label:<11} {change.path}")
    return lines


def _details(row: RepoStatus, lint: LintReport | None) -> list[str]:
    lines = _files(row)
    lines.extend(f"proposal {name}" for name in row.proposals)
    if lint is not None:
        lines.extend(finding.render() for finding in lint.findings)
    return lines


def _footer(row: RepoStatus, lint: LintReport | None) -> str:
    count = len(row.proposals)
    parts = [_plural(count, "open proposal") if count else "no open proposals"]
    if lint is not None:
        errors = _plural(len(lint.errors), "error")
        parts.append(f"lint: {errors}, {_plural(len(lint.warnings), 'warning')}")
    return " · ".join(parts)


def render_status(
    row: RepoStatus,
    remote: RemoteStatus | None,
    lint: LintReport | None,
    console: Console,
    *,
    verbose: bool,
    merge_requests: Sequence[MergeRequestState] = (),
    now: datetime | None = None,
) -> None:
    """Print the summary of one repository (or ``~/.kiro``) and its next step.

    ``remote`` None leaves out the central line: the row has no central repository, or
    the line was already printed for an earlier row. ``merge_requests`` (newest first)
    come from GitLab when a token is set; empty leaves the output as it was.
    """
    for heading in _heading(row, remote):
        console.print(heading, soft_wrap=True)
    if row.state in BROKEN:
        console.print(f"  {row.error or row.state}", markup=False, highlight=False)
    rows = collection_rows(row)
    if rows:
        console.print()
        console.print(_table(rows))
    details = _details(row, lint) if verbose else []
    if details:
        console.print()
    for line in details:
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    console.print()
    console.print(_footer(row, lint), markup=False, highlight=False)
    mr_lines = merge_request_lines(merge_requests, now or datetime.now(UTC), verbose=verbose)
    for line in mr_lines:
        console.print(f"merge request {line}", markup=False, highlight=False, soft_wrap=True)
    step = next_step(row, len(lint.errors) if lint else 0, merge_requests)
    console.print(f"Next: {step}", highlight=False)
