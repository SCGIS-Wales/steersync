import io

import pytest
from rich.console import Console

from steersync.fleet import Counts, FileChange, RemoteStatus, RepoStatus
from steersync.lint import LintFinding, LintReport
from steersync.status_view import CollectionRow, collection_rows, next_step, render_status

REMOTE = RemoteStatus(
    url="git@gitlab.example.com:team/kiro-project-configs.git",
    commit="d52d9192abcdef",
    offline=False,
    cache_age_seconds=10.0,
)
FILES = (
    FileChange("steering", "api.md", "push", "add"),
    FileChange("steering", "old.md", "push", "delete"),
    FileChange("skills", "review/SKILL.md", "pull", "update"),
    FileChange("steering", "both.md", "conflict", "both"),
)


def _row(**extra: object) -> RepoStatus:
    fields: dict[str, object] = {
        "path": "/home/jdoe/code/api",
        "project": "acme/api",
        "remote": REMOTE.url,
        "state": "diverged",
        "files": FILES,
    }
    return RepoStatus.model_validate({**fields, **extra})


def _render(
    row: RepoStatus,
    lint: LintReport | None = None,
    *,
    remote: RemoteStatus = REMOTE,
    verbose: bool = False,
) -> str:
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    render_status(row, remote, lint, console, verbose=verbose)
    return out.getvalue()


@pytest.mark.parametrize(
    ("state", "errors", "expected"),
    [
        ("local-ahead", 0, "steersync push"),
        ("central-ahead", 0, "steersync pull"),
        ("in-sync", 0, "nothing to do"),
        ("local-ahead", 2, "steersync lint --fix"),
        ("diverged", 0, "steersync pull, then compare the files marked both"),
        ("proposed", 0, "get the merge request reviewed"),
    ],
)
def test_next_step(state: str, errors: int, expected: str) -> None:
    row = RepoStatus.model_validate({"path": "/r", "project": "p", "remote": "u", "state": state})
    assert next_step(row, errors) == expected


@pytest.mark.parametrize("state", ["error", "unconfigured", "missing"])
def test_next_step_for_broken_rows(state: str) -> None:
    row = RepoStatus.model_validate({"path": "/r", "project": None, "remote": None, "state": state})
    assert next_step(row, 0).startswith("steersync ")


def test_collection_rows_group_and_sort() -> None:
    assert collection_rows(_row()) == [
        CollectionRow("skills", Counts(), Counts(0, 1, 0), 0),
        CollectionRow("steering", Counts(1, 0, 1), Counts(), 1),
    ]
    assert collection_rows(_row(files=())) == []


def test_render_is_a_summary() -> None:
    names = ("kiro-config/acme/api/jdoe-1", "kiro-config/acme/api/jdoe-2")
    text = _render(_row(proposals=names))
    assert text.splitlines()[0].split() == [
        "central",
        "git@gitlab.example.com:team/kiro-project-configs.git",
        "@",
        "d52d9192",
        "(refreshed",
        "10s",
        "ago)",
    ]
    assert "acme/api" in text
    assert "diverged" in text
    assert "+1 ~0 -1" in text
    assert "+0 ~1 -0" in text
    assert "api.md" not in text
    assert "jdoe-1" not in text
    assert "2 open proposals" in text
    assert text.rstrip().endswith("Next: steersync pull, then compare the files marked both")


def test_render_verbose_lists_files_proposals_and_lint() -> None:
    finding = LintFinding("steering/api.md", "fm-unknown-key", "warning", "unknown key")
    lint = LintReport(findings=(finding,), checked=1)
    text = _render(_row(proposals=("kiro-config/acme/api/jdoe-1",)), lint, verbose=True)
    assert "push add" in text
    assert "api.md" in text
    assert "pull update" in text
    assert "review/SKILL.md" in text
    assert "both.md" in text
    assert "kiro-config/acme/api/jdoe-1" in text
    assert "1 open proposal " in text
    assert "lint: 0 errors, 1 warning" in text
    assert "unknown key" in text


def test_render_in_sync_offline_and_broken_rows() -> None:
    offline = REMOTE.model_copy(update={"offline": True, "cache_age_seconds": None})
    text = _render(_row(state="in-sync", files=()), remote=offline)
    assert "offline, cached copy" in text
    assert "Collection" not in text
    assert "no open proposals" in text
    assert text.rstrip().endswith("Next: nothing to do")
    broken = _render(_row(state="error", files=(), error="central repository unreachable"))
    assert "central repository unreachable" in broken
    assert broken.rstrip().endswith("Next: steersync doctor")
    home = _render(_row(path="~/.kiro", project="global", state="in-sync", files=()))
    assert "global   ~/.kiro" in home
