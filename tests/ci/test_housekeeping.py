"""R14 housekeeping: superseded, stale and active-again proposals, against a fake GitLab."""

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from steersync import gitlab
from steersync.ci.ci_config import load_ci_config
from steersync.ci.cli_housekeeping import housekeeping_command
from steersync.ci.housekeeping import (
    STALE_MARKER,
    Action,
    Activity,
    HousekeepingContext,
    HousekeepingResult,
    Outcome,
    activity_of,
    plan,
    plan_staleness,
    plan_superseded,
    render_report,
    stale_label,
)
from steersync.config import Config, load_config
from tests.ci.conftest import commit_files

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
CI_CONFIG = load_ci_config(None)  # stale after 14 days, closed after 30
LABEL = "kiro-gate::stale"
TOKEN = "glpat-housekeeping-test-token"
CI_ENV = {
    "CI_API_V4_URL": "https://gitlab.example.test/api/v4",
    "CI_PROJECT_ID": "42",
    "CI_DEFAULT_BRANCH": "main",
    "KIRO_GATE_ADMIN_TOKEN": TOKEN,
}


def ago(days: float, now: datetime = NOW) -> datetime:
    return now - timedelta(days=days)


def mr(
    iid: int,
    branch: str,
    *,
    created: float = 40,
    updated: float = 1,
    labels: tuple[str, ...] = (),
    project: int | None = 42,
    now: datetime = NOW,
) -> gitlab.MrInfo:
    return gitlab.MrInfo(
        iid,
        branch,
        "jdoe",
        f"https://gitlab.example.test/acme/kiro/-/merge_requests/{iid}",
        project,
        ago(created, now),
        ago(updated, now),
        labels,
    )


@pytest.fixture
def config(env: dict[str, str]) -> Config:
    return load_config(workspace_root=None, env=env)


# --- planning -------------------------------------------------------------------------------


def test_superseded_keeps_the_newest_proposal_of_each_user_and_project(config: Config) -> None:
    mrs = [
        mr(3, "kiro-config/acme/api/jdoe-0123abcd", created=10),
        mr(7, "kiro-config/acme/api/jdoe-89abcdef", created=2),
        mr(5, "kiro-config/acme/api/jdoe", created=20),  # the stable form, same owner
        mr(4, "kiro-config/acme/api/rroe-0123abcd", created=20),  # another user
        mr(6, "kiro-config/global/jdoe-0123abcd", created=30),  # the global scope
        mr(8, "kiro-config/acme/web/jdoe-0123abcd", created=30),  # another project
        mr(9, "feature/unrelated", created=50),  # not a proposal
    ]
    actions = plan_superseded(config, mrs)
    assert [(a.kind, a.iid) for a in actions] == [("close-superseded", 3), ("close-superseded", 5)]
    assert "superseded by !7" in actions[0].reason
    assert "jdoe for acme/api" in actions[0].reason


@pytest.mark.parametrize(
    ("idle", "labels", "warned", "expected"),
    [
        (5, (), None, None),
        (15, (), None, "comment-stale"),
        (45, (), None, "comment-stale"),  # never warned: warn first, never close at once
        (20, (LABEL,), 6, None),  # warned, not yet idle long enough
        (31, (LABEL,), 17, "close-stale"),
        (31, (LABEL,), 3, None),  # warned only 3 days ago: 16 days of notice are due
        (31, (LABEL,), None, "close-stale"),  # label set by hand, no warning note
        (2, (LABEL,), 20, "unmark-stale"),
    ],
)
def test_staleness(
    idle: int, labels: tuple[str, ...], warned: int | None, expected: str | None
) -> None:
    proposal = mr(1, "kiro-config/acme/api/jdoe-0123abcd", labels=labels)
    activity = Activity(ago(idle), ago(warned) if warned is not None else None)
    action = plan_staleness(proposal, activity, CI_CONFIG, NOW)
    assert (action.kind if action else None) == expected


def test_activity_ignores_the_stale_warning() -> None:
    proposal = mr(1, "b", created=60, updated=0)
    assert activity_of(proposal, None) == Activity(ago(0), None)
    notes = [
        gitlab.Note(1, "added 1 commit", ago(25), system=True),
        gitlab.Note(2, f"<!-- {STALE_MARKER} -->\nidle", ago(10)),
        gitlab.Note(3, "no date"),
    ]
    assert activity_of(proposal, notes) == Activity(ago(25), ago(10))
    assert activity_of(proposal, []) == Activity(ago(60), None)
    undated = proposal._replace(created_at=None, updated_at=None)
    assert activity_of(undated, None).last.year == 1970


def test_plan_reads_notes_only_for_labelled_proposals(config: Config) -> None:
    mrs = [
        mr(1, "kiro-config/acme/api/jdoe-0123abcd", updated=20),
        mr(2, "kiro-config/acme/web/rroe-0123abcd", updated=0, labels=(LABEL,)),
        mr(3, "kiro-config/acme/ops/jdoe-0123abcd", updated=0, project=99),  # a fork
    ]
    asked: list[int] = []

    def notes_of(iid: int) -> list[gitlab.Note]:
        asked.append(iid)
        return [gitlab.Note(1, f"<!-- {STALE_MARKER} -->", ago(40)), gitlab.Note(2, "x", ago(35))]

    ctx = HousekeepingContext(config, CI_CONFIG, _client(), "main", project_id=42, now=lambda: NOW)
    planned, considered = plan(ctx, mrs, notes_of)
    assert considered == 2
    assert asked == [2]
    assert [(a.kind, a.iid, days) for a, days in planned] == [
        ("comment-stale", 1, 20),
        ("close-stale", 2, 35),
    ]
    off = ctx._replace(ci_config=load_ci_config("housekeeping:\n  close_superseded: false\n"))
    twins = [mr(4, "kiro-config/acme/api/jdoe-0123abcd"), mr(5, "kiro-config/acme/api/jdoe")]
    assert plan(off, twins, notes_of) == ([], 2)


def test_render_report() -> None:
    empty = HousekeepingResult((), 3, 1, dry_run=False)
    assert "Nothing to do." in render_report(empty, NOW)
    assert "3 open proposal(s) considered, 1 other" in render_report(empty, NOW)
    action = Action("close-stale", 4, "kiro-config/a|b/jdoe", "", "no activity for 31 day(s)")
    failed = HousekeepingResult((Outcome(action, False, "HTTP 403"),), 1, 0, dry_run=False)
    text = render_report(failed, NOW)
    assert "| !4 | `kiro-config/a\\|b/jdoe` | closed (stale) |" in text
    assert "failed: HTTP 403" in text
    assert failed.exit_code == 9
    dry = HousekeepingResult((Outcome(action, False),), 1, 0, dry_run=True)
    assert "dry run" in render_report(dry, NOW)
    assert "| planned |" in render_report(dry, NOW)
    assert dry.exit_code == 0


def _client() -> gitlab.GitLabClient:
    return gitlab.client_from_ci_env(CI_ENV, token_env="KIRO_GATE_ADMIN_TOKEN")


# --- the command against a fake GitLab ------------------------------------------------------


def _stamp(days: float) -> str:
    return ago(days, datetime.now(UTC)).isoformat()


class FakeGitLab:
    """Open merge requests and their notes in memory; records every change."""

    def __init__(self) -> None:
        self.mrs: list[dict[str, Any]] = []
        self.notes: dict[int, list[dict[str, Any]]] = {}
        self.posted: list[tuple[int, str]] = []
        self.put: list[tuple[int, dict[str, Any]]] = []
        self.fail_iid: int | None = None
        self.fail_list = False

    def add(self, iid: int, branch: str, **fields: Any) -> None:
        self.mrs.append(
            {
                "iid": iid,
                "source_branch": branch,
                "author": {"username": "jdoe"},
                "web_url": f"https://gitlab.example.test/acme/kiro/-/merge_requests/{iid}",
                "source_project_id": 42,
                "created_at": _stamp(40),
                "updated_at": _stamp(1),
                "labels": [],
                **fields,
            }
        )

    def __call__(self, request: urllib.request.Request, timeout: int = 0) -> Any:
        del timeout
        url = urllib.parse.urlsplit(request.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        data = request.data
        body: dict[str, Any] = json.loads(data) if isinstance(data, bytes) else {}
        method, parts = request.get_method(), url.path.split("/")
        if self.fail_list and method == "GET":
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)  # type: ignore[arg-type]
        if method != "GET" and self.fail_iid is not None and str(self.fail_iid) in parts:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)  # type: ignore[arg-type]
        payload: Any
        if method == "GET" and parts[-1] == "merge_requests":
            assert query["state"] == "opened"
            payload = self.mrs if query.get("page") == "1" else []
        elif method == "GET" and parts[-1] == "notes":
            payload = self.notes.get(int(parts[-2]), []) if query.get("page") == "1" else []
        elif method == "POST" and parts[-1] == "notes":
            self.posted.append((int(parts[-2]), body["body"]))
            payload = {"id": len(self.posted)}
        elif method == "PUT":
            self.put.append((int(parts[-1]), body))
            payload = {"iid": int(parts[-1])}
        else:  # pragma: no cover - a test asked for something unexpected
            raise AssertionError(request.full_url)
        return _Response(json.dumps(payload).encode("utf-8"))


class _Response:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def read(self) -> bytes:
        return self.data


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitLab:
    gitlab_fake = FakeGitLab()
    monkeypatch.setattr(urllib.request, "urlopen", gitlab_fake)
    return gitlab_fake


@pytest.fixture
def central(repo: Path, env: dict[str, str]) -> Callable[[str], Path]:
    """The default branch of ``repo`` with ``steersync-ci.yaml``; returns the checkout."""

    def make(ci_yaml: str) -> Path:
        commit_files(repo, env, {"steersync-ci.yaml": ci_yaml, "README.md": "# Kiro\n"})
        return repo

    return make


def _invoke(repo: Path, tmp_path: Path, *extra: str) -> Any:
    report = tmp_path / "out" / "housekeeping.md"
    args = ["--repo", str(repo), "--report", str(report), *extra]
    return CliRunner().invoke(housekeeping_command, args, env=CI_ENV), report


def _seed(fake: FakeGitLab) -> None:
    fake.add(1, "kiro-config/acme/api/jdoe-0123abcd", created_at=_stamp(9))
    fake.add(2, "kiro-config/acme/api/jdoe-89abcdef", created_at=_stamp(3))
    fake.add(3, "kiro-config/acme/web/rroe-0123abcd", updated_at=_stamp(16))
    fake.add(4, "kiro-config/acme/ops/jdoe-0123abcd", labels=["team-gate::stale"])
    fake.notes[4] = [
        {"id": 1, "body": f"<!-- {STALE_MARKER} -->", "created_at": _stamp(20)},
        {"id": 2, "body": "added 1 commit", "created_at": _stamp(40), "system": True},
    ]
    fake.add(5, "kiro-config/acme/db/jdoe-0123abcd", source_project_id=77)  # a fork
    fake.add(6, "renovate/kiro-cli", updated_at=_stamp(90))  # not a proposal
    fake.add(7, "kiro-config/acme/qa/jdoe-0123abcd", labels=["team-gate::stale"])
    fake.notes[7] = [
        {"id": 3, "body": f"<!-- {STALE_MARKER} -->", "created_at": _stamp(20)},
        {"id": 4, "body": "Still needed, rebasing now.", "created_at": _stamp(1)},
    ]


def test_housekeeping_command(
    central: Callable[[str], Path], fake: FakeGitLab, tmp_path: Path
) -> None:
    repo = central("version: 1\nreporting:\n  label_prefix: team-gate\n")
    _seed(fake)
    result, report = _invoke(repo, tmp_path)
    assert result.exit_code == 0, result.output
    assert "housekeeping: 5 proposal(s), 4 action(s) done, 0 failed" in result.output
    assert [iid for iid, _ in fake.posted] == [1, 3, 4]
    assert "superseded by !2" in fake.posted[0][1]
    assert STALE_MARKER in fake.posted[1][1]
    assert "Reopen it" in fake.posted[2][1]
    assert fake.put == [
        (1, {"state_event": "close"}),
        (3, {"add_labels": "team-gate::stale"}),
        (4, {"state_event": "close"}),
        (7, {"remove_labels": "team-gate::stale"}),
    ]
    text = report.read_text(encoding="utf-8")
    assert "5 open proposal(s) considered, 2 other open merge request(s)" in text
    assert text.count("| done |") == 4
    assert TOKEN not in result.output + text


def test_housekeeping_dry_run_changes_nothing(
    central: Callable[[str], Path], fake: FakeGitLab, tmp_path: Path
) -> None:
    repo = central("version: 1\n")
    _seed(fake)
    result, report = _invoke(repo, tmp_path, "--dry-run")
    assert result.exit_code == 0, result.output
    assert "2 action(s) planned" in result.output  # !4 carries another prefix's label
    assert fake.posted == []
    assert fake.put == []
    assert "dry run" in report.read_text(encoding="utf-8")


def test_a_failed_action_is_reported_and_the_rest_go_on(
    central: Callable[[str], Path], fake: FakeGitLab, tmp_path: Path
) -> None:
    repo = central("version: 1\n")
    _seed(fake)
    fake.fail_iid = 1
    result, report = _invoke(repo, tmp_path)
    assert result.exit_code == 9
    assert "steersync: error: !1:" in result.output
    assert [iid for iid, _ in fake.posted] == [3]
    assert "failed: GitLab API" in report.read_text(encoding="utf-8")
    assert TOKEN not in result.output


def test_listing_failure_exits_9(
    central: Callable[[str], Path], fake: FakeGitLab, tmp_path: Path
) -> None:
    repo = central("version: 1\n")
    fake.fail_list = True
    result, report = _invoke(repo, tmp_path)
    assert result.exit_code == 9
    assert "steersync: error:" in result.output
    assert not report.exists()


def test_missing_token_exits_9(central: Callable[[str], Path], tmp_path: Path) -> None:
    repo = central("version: 1\n")
    report = tmp_path / "h.md"
    result = CliRunner().invoke(
        housekeeping_command,
        ["--repo", str(repo), "--report", str(report)],
        env={**CI_ENV, "KIRO_GATE_ADMIN_TOKEN": ""},
    )
    assert result.exit_code == 9
    assert "KIRO_GATE_ADMIN_TOKEN is not set" in result.output


def test_stale_label_follows_the_prefix() -> None:
    assert stale_label(CI_CONFIG) == LABEL
    assert stale_label(load_ci_config("reporting:\n  label_prefix: x\n")) == "x::stale"


def test_labels_are_names_or_objects() -> None:
    assert gitlab._labels(["a", {"name": "b"}, {"x": 1}, 3, ""]) == ("a", "b")
    assert gitlab._labels(None) == ()
