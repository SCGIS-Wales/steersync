"""The plain ``steersync fleet status`` table (rich), for pipes, scripts and ``--plain``.

The cells are those of the full screen application (:mod:`steersync.fleet_view`). The CLI
imports this module lazily so other commands keep their start up time. Colour never carries
meaning on its own: every state is a glyph and a word, and ``NO_COLOR`` or a plain terminal
turns colour off.
"""

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from steersync.fleet import FleetReport, RepoStatus
from steersync.fleet_view import (
    age_text,
    count_cell,
    proposal_cell,
    pull_cell,
    short_path,
    state_cell,
)

BROKEN = frozenset({"error", "missing", "unconfigured"})


def header(report: FleetReport) -> list[str]:
    lines = []
    for remote in report.remotes:
        commit = (remote.commit or "?")[:8]
        state = "offline, cached copy" if remote.offline else "refreshed"
        problem = f"  ERROR {remote.error}" if remote.error else ""
        lines.append(
            f"central: {remote.url} @ {commit} ({state} {age_text(remote.cache_age_seconds)})"
            + problem
        )
    count = len([r for r in report.repositories if not r.is_global()])
    lines.append(f"{count} repositories, {report.needing_attention()} need attention")
    return lines


HEADINGS = ("#", "Repository", "Project", "State", "Push", "Pull", "Proposal")
WRAPS = frozenset({1, 2})  # only the names fold; states, counts and numbers never wrap


def _cells(repo: RepoStatus, index: int, home: str) -> tuple[str, ...]:
    label = "g" if repo.is_global() else str(index)
    path = f"{repo.path} (global)" if repo.is_global() else short_path(repo.path, home)
    state = state_cell(repo)[0]
    if repo.state in BROKEN:
        return (label, path, repo.project or "none", state, "", "", "")
    return (
        label,
        path,
        repo.project or "none",
        state,
        count_cell(repo.push),
        pull_cell(repo),
        proposal_cell(repo),
    )


def table(report: FleetReport, *, home: str = "") -> Table:
    grid = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, header_style="bold")
    for position, heading in enumerate(HEADINGS):
        wraps = position in WRAPS
        grid.add_column(heading, no_wrap=not wraps, overflow="fold" if wraps else "ellipsis")
    for index, repo in enumerate(report.repositories, 1):
        cells = _cells(repo, index, home)
        grid.add_row(*cells[:3], Text(cells[3], state_cell(repo)[1]), *cells[4:])
    return grid


def problems(report: FleetReport, *, home: str = "") -> list[str]:
    """One line per row with an error, under the table: ``{path}: {error}``."""
    return [
        f"{short_path(repo.path, home)}: {repo.error}" for repo in report.repositories if repo.error
    ]


def render(report: FleetReport, console: Console, *, home: str = "") -> None:
    for line in header(report):
        console.print(line, highlight=False)
    console.print()
    if not report.repositories:
        console.print("No repositories yet. Run: steersync fleet scan ~/code")
        return
    console.print(table(report, home=home))
    lines = problems(report, home=home)
    if lines:
        console.print()
    for line in lines:
        console.print(line, highlight=False)
