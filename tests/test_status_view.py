import io
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from rich.console import Console

from steersync import gitlab
from steersync.fleet import Counts, FileChange, RemoteStatus, RepoStatus
from steersync.lint import LintFinding, LintReport
from steersync.status_view import (
    CollectionRow,
    collection_rows,
    merge_request_lines,
    next_step,
    render_status,
)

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


# --- merge request states (steersync status with a GitLab token) ------------------------------

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
MINE = "kiro-config/acme/api/jdoe-"


def _mr(iid: int, state: str, hours: float | None = 2.0, branch: str = MINE + "aaaa") -> Any:
    changed = None if hours is None else NOW - timedelta(hours=hours)
    return gitlab.MergeRequestState(
        iid, f"https://gitlab.example.com/mr/{iid}", branch, state, changed
    )


def test_render_lists_merge_requests_and_says_pull_after_a_merge() -> None:
    row = _row(state="central-ahead", files=())
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    merged = _mr(123, "merged")
    render_status(row, REMOTE, None, console, verbose=False, merge_requests=[merged], now=NOW)
    text = out.getvalue()
    assert "merge request !123 merged 2 hours ago" in text
    assert MINE not in text
    assert text.rstrip().endswith("Next: steersync pull")
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    render_status(row, REMOTE, None, console, verbose=True, merge_requests=[merged], now=NOW)
    assert f"!123 merged 2 hours ago  {MINE}aaaa" in out.getvalue()


@pytest.mark.parametrize(
    ("hours", "words"),
    [
        (None, ""),
        (0.01, " just now"),
        (0.5, " 30 minutes ago"),
        (1.0, " 60 minutes ago"),
        (5.0, " 5 hours ago"),
        (72.0, " 3 days ago"),
        (24 * 30, " 30 days ago"),
    ],
)
def test_merge_request_lines_say_how_long_ago(hours: float | None, words: str) -> None:
    assert merge_request_lines([_mr(7, "closed", hours)], NOW, verbose=False) == [
        f"!7 closed{words}"
    ]
    assert merge_request_lines([_mr(8, "opened", hours)], NOW, verbose=False) == ["!8 open"]


def test_next_step_with_merge_requests() -> None:
    def row(state: str) -> RepoStatus:
        return RepoStatus.model_validate(
            {"path": "/r", "project": "p", "remote": "u", "state": state}
        )

    opened, merged, closed = _mr(1, "opened"), _mr(2, "merged"), _mr(3, "closed")
    assert next_step(row("proposed"), 0, [opened, merged]) == "get the merge request reviewed (!1)"
    assert next_step(row("local-ahead"), 0, [opened]) == "steersync push"
    assert next_step(row("central-ahead"), 0, [merged, closed]) == "steersync pull"
    assert next_step(row("local-ahead"), 0, [merged]) == "steersync pull"
    assert next_step(row("in-sync"), 0, [merged]) == "nothing to do"
    assert next_step(row("in-sync"), 0, [closed]) == "nothing to do"
    assert next_step(row("error"), 0, [merged]) == "steersync doctor"
    assert next_step(row("central-ahead"), 1, [merged]) == "steersync lint --fix"


class _Opener:
    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.urls: list[str] = []
        self.timeouts: list[float] = []

    def __call__(self, request: urllib.request.Request, timeout: float = 0) -> io.BytesIO:
        self.urls.append(request.full_url)
        self.timeouts.append(timeout)
        if isinstance(self.answer, Exception):
            raise self.answer
        return io.BytesIO(json.dumps(self.answer).encode("utf-8"))


def _client(opener: _Opener) -> gitlab.GitLabClient:
    return gitlab.GitLabClient(
        "https://gitlab.example.com/api/v4", "acme/configs", "glpat-test", "main", 7, opener=opener
    )


def _item(iid: int, branch: str, state: str, **stamps: str) -> dict[str, object]:
    return {"iid": iid, "web_url": f"u/{iid}", "source_branch": branch, "state": state, **stamps}


def test_recent_merge_requests_one_request_filtered() -> None:
    recent = (NOW - timedelta(hours=3)).isoformat()
    old = (NOW - timedelta(days=30)).isoformat()
    opener = _Opener(
        [
            _item(1, MINE + "a", "merged", merged_at=recent),
            _item(2, MINE + "b", "closed", closed_at=old),  # too old
            _item(3, "kiro-config/acme/api/other-c", "opened", updated_at=old),  # listed branch
            _item(4, "kiro-config/acme/api/other-d", "merged", merged_at=recent),  # not mine
            _item(5, MINE + "e", "locked", updated_at="2026-12-06T10:00:00"),
            _item(6, MINE + "f", "opened", updated_at="not a date"),
            "junk",
        ]
    )
    found = gitlab.recent_merge_requests(
        _client(opener), ["kiro-config/acme/api/other-c"], source_prefix=MINE, now=NOW
    )
    assert [(mr.iid, mr.state) for mr in found] == [
        (1, "merged"),
        (3, "opened"),
        (5, "opened"),
        (6, "opened"),
    ]
    assert found[0].changed_at == NOW - timedelta(hours=3)
    assert found[2].changed_at == datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    assert found[3].changed_at is None
    assert found[0].to_dict()["changed_at"] == (NOW - timedelta(hours=3)).isoformat()
    assert found[3].to_dict()["changed_at"] is None
    assert len(opener.urls) == 1
    assert "state=all" in opener.urls[0]
    assert "target_branch=main" in opener.urls[0]
    assert opener.timeouts == [7]
    only_merged = gitlab.recent_merge_requests(
        _client(opener), (), source_prefix=MINE, states=("merged",), now=NOW
    )
    assert [mr.iid for mr in only_merged] == [1]
    assert gitlab.recent_merge_requests(_client(opener), (), now=NOW) == []


@pytest.mark.parametrize(
    "answer",
    [
        urllib.error.URLError("name or service not known"),
        TimeoutError("timed out"),
        [{"no": "iid"}],
    ],
)
def test_recent_merge_requests_swallow_failures(answer: object) -> None:
    opener = _Opener(answer)
    assert gitlab.recent_merge_requests(_client(opener), [MINE + "a"], source_prefix=MINE) == []
    assert len(opener.urls) == 1  # one attempt, no retry


def test_recent_merge_requests_empty_payload() -> None:
    assert gitlab.recent_merge_requests(_client(_Opener(None)), [MINE]) == []
