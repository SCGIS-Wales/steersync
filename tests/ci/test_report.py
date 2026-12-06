"""R10 overlap and R12 note and labels: ``steersync ci report`` against a fake GitLab.

The GitLab API is faked at ``urllib.request.urlopen`` (the client looks it up per call);
git runs for real against a bare "origin" whose ``refs/merge-requests/<iid>/head`` refs
are made with ``update-ref``, as GitLab keeps them.
"""

import email.message
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from steersync import gitlab, gitops
from steersync.ci.cli_report import labels_for, report_command
from steersync.ci.model import FileScore, Finding, Proposal, Summary
from steersync.ci.overlap import Overlap, find_overlaps, overlap_findings, overlapping_paths
from steersync.ci.pipeline import MrContext, evaluate_mr
from steersync.ci.report_json import render_summary_json, summary_from_json
from steersync.config import Config, load_config
from tests.ci.conftest import commit_files, git_bytes, git_text
from tests.ci.test_mr import BASE_FILES, DIGEST, PROJECT, PYTHON_DOC, STEERING, TESTING_DOC

API = "https://gitlab.example.com/api/v4"
JOB_TOKEN = "job-token-do-not-leak"
REPORT_TOKEN = "report-token-do-not-leak"
MARKER = "steersync-ci:report v1"


# --- summary.json round trip ---------------------------------------------------------------

SUMMARY = Summary(
    kind="mr",
    exit_code=20,
    findings=(
        Finding("scope", "projects/acme/web/a.md", "error", "outside the project", 20),
        Finding("lint", "x.md", "warning", "long line", 0, line=3),
        Finding("secret", "y.md", "error", "a secret", 20, secret=True),
        Finding("overlap", "x.md", "warning", "open merge request !2 also changes x.md"),
    ),
    checks_run=("fork", "scope", "lint", "overlap"),
    scores=(FileScore("x.md", 87, "B", {"schema": 20, "limits": 15}),),
    proposal=Proposal("kiro-config/acme/api/jdoe", "project", "acme/api", "jdoe", None),
    changed=("x.md", "y.md"),
)


def test_summary_round_trip() -> None:
    assert summary_from_json(render_summary_json(SUMMARY)) == SUMMARY
    bare = Summary("main", 0, (), ())
    assert summary_from_json(render_summary_json(bare)) == bare


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (None, "not JSON"),
        ([], "top level"),
        ({"kind": "other"}, "kind must be one of"),
        ({"exit_code": "1"}, "exit_code must be an integer"),
        ({"exit_code": True}, "exit_code must be an integer"),
        ({"findings": [1]}, "findings must be a list of objects"),
        ({"checks_run": [1]}, "checks_run must be a list of strings"),
        ({"findings": [{"check": "c", "level": "fatal", "message": "m"}]}, "level"),
        ({"findings": [{"check": 1, "level": "note", "message": "m"}]}, "check must be"),
        ({"findings": [{"check": "c", "level": "note", "message": "m", "path": 3}]}, "path"),
        ({"findings": [{"check": "c", "level": "note", "message": "m", "line": "3"}]}, "line"),
        ({"scores": [{"path": "p", "score": 1, "grade": "A", "signals": []}]}, "signals"),
        ({"proposal": "x"}, "proposal must be"),
        ({"proposal": {"branch": "b", "scope": "x", "user": "u"}}, "scope"),
    ],
)
def test_summary_from_json_rejects_bad_input(change: Any, message: str) -> None:
    if change is None:
        text = "{not json"
    elif isinstance(change, list):
        text = "[]"
    else:
        text = json.dumps({**json.loads(render_summary_json(SUMMARY)), **change})
    with pytest.raises(ValueError, match=message):
        summary_from_json(text)


# --- labels and the pure overlap function --------------------------------------------------


def test_labels_for() -> None:
    passed = Summary("mr", 0, (), ())
    assert labels_for(passed, "kiro-gate") == (
        ["kiro-gate::passed"],
        ["kiro-gate::failed", "kiro-gate::overlap"],
    )
    assert labels_for(SUMMARY, "gate") == (["gate::failed", "gate::overlap"], ["gate::passed"])
    skipped = Summary("mr", 0, (Finding("overlap", None, "note", "overlap check skipped"),), ())
    assert "kiro-gate::overlap" in labels_for(skipped, "kiro-gate")[1]


def test_overlapping_paths_is_sorted_and_exact() -> None:
    two = gitlab.MrInfo(2, "b2", "rroe", "https://gitlab.example.com/acme/mr/2", 7)
    nine = gitlab.MrInfo(9, "b9", "", "", 7)
    others = {9: (nine, ["a.md", "z.md"]), 2: (two, {"b.md", "a.md", "c.md"})}
    found = overlapping_paths(["a.md", "b.md", "z.md", "a.md/x"], others)
    assert found == [
        Overlap("a.md", 2, "rroe", two.web_url),
        Overlap("b.md", 2, "rroe", two.web_url),
        Overlap("a.md", 9, "", ""),
        Overlap("z.md", 9, "", ""),
    ]
    assert overlapping_paths([], others) == []
    findings = overlap_findings(found)
    assert [(f.check, f.path, f.level, f.exit_code) for f in findings] == [
        ("overlap", "a.md", "warning", 0),
        ("overlap", "a.md", "warning", 0),
    ]
    assert "!2 by @rroe also changes a.md, b.md (https://" in findings[0].message
    assert "!9 also changes a.md, z.md;" in findings[1].message


# --- a fake GitLab -------------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class FakeGitLab:
    """Open merge requests, notes and labels of project 7, kept in memory."""

    def __init__(self, merge_requests: list[dict[str, Any]] | None = None) -> None:
        self.merge_requests = merge_requests or []
        self.notes: dict[int, dict[int, str]] = {}
        self.labels: dict[int, set[str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.headers: list[dict[str, str]] = []
        self.fail: int | None = None
        self.next_id = 100

    def __call__(self, request: urllib.request.Request, timeout: int = 0) -> FakeResponse:
        del timeout
        url = urllib.parse.urlsplit(request.full_url)
        prefix = "/api/v4/projects/7/"
        assert url.path.startswith(prefix), url.path
        path, method = url.path.removeprefix(prefix), request.get_method()
        query = dict(urllib.parse.parse_qsl(url.query))
        self.calls.append((method, path))
        self.headers.append(dict(request.header_items()))
        if self.fail:
            raise urllib.error.HTTPError(
                request.full_url,
                self.fail,
                "error",
                email.message.Message(),
                io.BytesIO(b'{"message":"no"}'),
            )
        body = json.loads(request.data) if isinstance(request.data, bytes) else {}
        parts = path.split("/")
        answer: Any = None
        if path == "merge_requests" and method == "GET":
            answer = self.merge_requests if query.get("page") == "1" else []
        elif parts[2:3] == ["notes"]:
            notes = self.notes.setdefault(int(parts[1]), {})
            if method == "GET":
                page = query.get("page") == "1"
                answer = [{"id": i, "body": b} for i, b in notes.items()] if page else []
            elif method == "POST":
                self.next_id += 1
                notes[self.next_id] = body["body"]
                answer = {"id": self.next_id}
            else:
                notes[int(parts[3])] = body["body"]
                answer = {"id": int(parts[3])}
        elif method == "PUT" and len(parts) == 2:
            labels = self.labels.setdefault(int(parts[1]), set())
            labels |= set(filter(None, body.get("add_labels", "").split(",")))
            labels -= set(body.get("remove_labels", "").split(","))
            answer = {"iid": int(parts[1])}
        return FakeResponse(json.dumps(answer).encode("utf-8"))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitLab:
    server = FakeGitLab()
    monkeypatch.setattr(urllib.request, "urlopen", server)
    return server


# --- steersync ci report -------------------------------------------------------------------


@pytest.fixture
def ci_env(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = {
        "CI_API_V4_URL": API,
        "CI_PROJECT_ID": "7",
        "KIRO_GATE_REPORT_TOKEN": REPORT_TOKEN,
        "CI_JOB_URL": "https://gitlab.example.com/acme/kiro-config/-/jobs/42",
    }
    for key in ("CI_MERGE_REQUEST_IID", "CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "CI_JOB_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return {**env, **values}


def _write(tmp_path: Path, summary: Summary) -> Path:
    path = tmp_path / "summary.json"
    path.write_text(render_summary_json(summary), encoding="utf-8")
    return path


def _report(tmp_path: Path, *args: str) -> Any:
    return CliRunner().invoke(report_command, ["--repo", str(tmp_path), *args])


def test_the_note_is_created_once_and_updated_on_the_second_run(
    fake: FakeGitLab, ci_env: dict[str, str], tmp_path: Path
) -> None:
    fake.notes[5] = {1: "a human comment"}
    passed = Summary("mr", 0, (), ("scope",))
    result = _report(tmp_path, "--summary", str(_write(tmp_path, passed)), "--mr", "5")
    assert result.exit_code == 0, result.output
    assert "summary note 101 on !5" in result.output
    assert set(fake.notes[5]) == {1, 101}
    first = fake.notes[5][101]
    assert first.startswith(f"<!-- {MARKER} -->")
    assert "passed" in first
    assert "jobs/42/artifacts/browse/reports" in first
    assert fake.labels[5] == {"kiro-gate::passed"}

    result = _report(tmp_path, "--summary", str(_write(tmp_path, SUMMARY)), "--mr", "5")
    assert result.exit_code == 0, result.output
    assert set(fake.notes[5]) == {1, 101}  # updated in place, not a second note
    assert "failed" in fake.notes[5][101]
    assert fake.notes[5][1] == "a human comment"
    assert fake.labels[5] == {"kiro-gate::failed", "kiro-gate::overlap"}
    assert [c for c in fake.calls if c[0] == "POST"] == [("POST", "merge_requests/5/notes")]
    assert all(h.get("Private-token") == REPORT_TOKEN for h in fake.headers)
    assert REPORT_TOKEN not in result.output


def test_report_reads_settings_from_the_target_branch(
    fake: FakeGitLab, ci_env: dict[str, str], tmp_path: Path, repo: Path
) -> None:
    yaml = "version: 1\nreporting:\n  label_prefix: gate\n  max_findings_in_note: 1\n"
    commit_files(repo, ci_env, {"steersync-ci.yaml": yaml})
    summary_path = _write(tmp_path, SUMMARY)
    args = ["--summary", str(summary_path), "--mr", "6", "--artifacts-url", "https://x/a"]
    result = CliRunner().invoke(
        report_command,
        [*args, "--repo", str(repo)],
        env={"CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main"},
    )
    assert result.exit_code == 0, result.output  # origin/main does not exist here
    assert "using the default reporting settings" in result.output
    fake.labels.clear()
    result = CliRunner().invoke(
        report_command, [*args, "--repo", str(repo), "--target-ref", "main"]
    )
    assert result.exit_code == 0, result.output
    assert fake.labels[6] == {"gate::failed", "gate::overlap"}
    note = next(iter(fake.notes[6].values()))
    assert "... and 3 more." in note
    assert "(https://x/a)" in note


def test_report_falls_back_to_defaults_without_the_target_config(
    fake: FakeGitLab, ci_env: dict[str, str], tmp_path: Path, repo: Path
) -> None:
    summary_path = _write(tmp_path, SUMMARY)
    result = CliRunner().invoke(
        report_command,
        ["--summary", str(summary_path), "--mr", "6", "--repo", str(repo), "--target-ref", "nope"],
    )
    assert result.exit_code == 0, result.output
    assert "using the default reporting settings" in result.output
    assert fake.labels[6] == {"kiro-gate::failed", "kiro-gate::overlap"}


def test_report_exits_9_when_gitlab_fails_and_never_prints_the_token(
    fake: FakeGitLab, ci_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.fail = 403
    summary_path = str(_write(tmp_path, SUMMARY))
    result = _report(tmp_path, "--summary", summary_path, "--mr", "5")
    assert result.exit_code == 9
    assert "refused with HTTP 403" in result.output
    assert REPORT_TOKEN not in result.output
    monkeypatch.delenv("KIRO_GATE_REPORT_TOKEN")
    result = _report(tmp_path, "--summary", summary_path, "--mr", "5")
    assert result.exit_code == 9
    assert "KIRO_GATE_REPORT_TOKEN is not set" in result.output


def test_report_rejects_a_bad_summary(ci_env: dict[str, str], tmp_path: Path) -> None:
    bad = tmp_path / "summary.json"
    bad.write_text("{}", encoding="utf-8")
    result = _report(tmp_path, "--summary", str(bad), "--mr", "5")
    assert result.exit_code == 2
    assert "invalid summary.json" in result.output


def test_report_reports_a_bad_configuration(
    ci_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = tmp_path / "steersync.yaml"
    broken.write_text("remote: [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("STEERSYNC_CONFIG", str(broken))
    result = _report(tmp_path, "--summary", str(_write(tmp_path, SUMMARY)), "--mr", "5")
    assert result.exit_code not in (0, 9)
    assert "steersync: error:" in result.output


# --- R10 overlap against real git ----------------------------------------------------------


def _mr(iid: int, branch: str, author: str, project_id: int = 7) -> dict[str, Any]:
    return {
        "iid": iid,
        "source_branch": branch,
        "author": {"username": author},
        "web_url": f"https://gitlab.example.com/acme/kiro-config/-/merge_requests/{iid}",
        "source_project_id": project_id,
    }


class Proposals:
    def __init__(self, clone: Path, config: Config, base: str, head: str, env: dict[str, str]):
        self.clone, self.config, self.base, self.head, self.env = clone, config, base, head, env


@pytest.fixture
def proposals(
    make_repo: Callable[..., Path],
    env: dict[str, str],
    tmp_path: Path,
    fake: FakeGitLab,
) -> Proposals:
    """Origin with five open merge requests into main; !1 is ours (acme/api, jdoe)."""
    origin = make_repo("origin", bare=True)
    base = commit_files(origin, env, BASE_FILES)
    loaded = load_config(workspace_root=None, env=env)
    remote = loaded.remote.model_copy(update={"allow_local": True})  # file remotes in tests
    config = loaded.model_copy(update={"remote": remote})

    def branch(project: str, user: str) -> str:
        return gitops.build_branch_name(config, project=project, user=user, content_hash=DIGEST)

    mine, theirs = branch(PROJECT, "jdoe"), branch(PROJECT, "rroe")
    edited = PYTHON_DOC + "\nPin every dependency.\n"
    specs: list[tuple[int, str, str, dict[str, Any], int]] = [
        (1, mine, "jdoe", {f"{STEERING}/python.md": edited, f"{STEERING}/t.md": TESTING_DOC}, 7),
        (2, theirs, "rroe", {f"{STEERING}/python.md": PYTHON_DOC + "\nUse uv.\n"}, 7),
        (3, branch("acme/web", "sroe"), "sroe", {f"{STEERING}/python.md": edited}, 7),
        (4, "feature/manual", "jdoe", {f"{STEERING}/python.md": edited}, 7),
        (5, branch(PROJECT, "fork"), "fork", {f"{STEERING}/python.md": edited}, 99),
        (6, branch(PROJECT, "late"), "late", {f"{STEERING}/other.md": TESTING_DOC}, 7),
    ]
    heads: dict[int, str] = {}
    for iid, name, _author, files, _project in specs:
        heads[iid] = commit_files(origin, env, files, parent=base, ref=f"refs/heads/{name}")
        git_bytes("update-ref", f"refs/merge-requests/{iid}/head", heads[iid], cwd=origin, env=env)
    fake.merge_requests = [
        _mr(iid, name, author, project) for iid, name, author, _, project in specs
    ]
    fake.merge_requests.append(_mr(7, branch(PROJECT, "gone"), "gone"))  # no head ref
    clone = tmp_path / "clone"
    git_bytes("clone", "-q", str(origin), str(clone), cwd=tmp_path, env=env)
    return Proposals(clone, config, base, heads[1], env)


def _ci(env: dict[str, str], iid: str = "1") -> dict[str, str]:
    return {
        **env,
        "CI_MERGE_REQUEST_IID": iid,
        "CI_JOB_TOKEN": JOB_TOKEN,
        "CI_API_V4_URL": API,
        "CI_PROJECT_ID": "7",
    }


def _context(p: Proposals, env: dict[str, str]) -> MrContext:
    branch = gitops.build_branch_name(p.config, project=PROJECT, user="jdoe", content_hash=DIGEST)
    return MrContext(p.config, p.clone, p.base, "origin/main", branch, p.head, env)


def test_two_proposals_changing_one_file_produce_an_overlap_warning_and_exit_0(
    proposals: Proposals, fake: FakeGitLab
) -> None:
    summary = evaluate_mr(_context(proposals, _ci(proposals.env))).summary
    assert summary.exit_code == 0
    assert "overlap" in summary.checks_run
    overlaps = [f for f in summary.findings if f.check == "overlap"]
    assert len(overlaps) == 1
    finding = overlaps[0]
    assert (finding.path, finding.level, finding.exit_code) == (
        f"{STEERING}/python.md",
        "warning",
        0,
    )
    assert "!2 by @rroe also changes" in finding.message
    assert "merge_requests/2" in finding.message
    # One API listing, sent with the job token header.
    assert fake.calls == [("GET", "merge_requests")]
    assert fake.headers[0]["Job-token"] == JOB_TOKEN
    assert "Private-token" not in fake.headers[0]
    assert JOB_TOKEN not in render_summary_json(summary)


def test_overlap_does_not_run_without_a_merge_request_or_a_token(
    proposals: Proposals, fake: FakeGitLab
) -> None:
    for env in (proposals.env, {**_ci(proposals.env), "CI_JOB_TOKEN": ""}):
        summary = evaluate_mr(_context(proposals, env)).summary
        assert "overlap" not in summary.checks_run
    assert fake.calls == []


def test_overlap_failures_are_a_note_and_never_fail_the_gate(
    proposals: Proposals, fake: FakeGitLab
) -> None:
    fake.fail = 403
    summary = evaluate_mr(_context(proposals, _ci(proposals.env))).summary
    assert summary.exit_code == 0
    notes = [f for f in summary.findings if f.check == "overlap"]
    assert [(f.level, f.exit_code) for f in notes] == [("note", 0)]
    assert notes[0].message.startswith("overlap check skipped: GitLab API GET merge_requests")
    assert JOB_TOKEN not in notes[0].message
    # Missing CI variables for the API client.
    env = {k: v for k, v in _ci(proposals.env).items() if k != "CI_API_V4_URL"}
    summary = evaluate_mr(_context(proposals, env)).summary
    skipped = [f.message for f in summary.findings if f.check == "overlap"]
    assert skipped == ["overlap check skipped: " + gitlab_ci_env_message()]


def gitlab_ci_env_message() -> str:
    return "CI_API_V4_URL and CI_PROJECT_ID must be set (run inside a GitLab CI job)"


def test_find_overlaps_directly(proposals: Proposals, fake: FakeGitLab) -> None:
    client = gitlab.client_from_ci_env(_ci(proposals.env))
    kwargs: dict[str, Any] = {
        "client": client,
        "my_iid": 1,
        "target_ref": "origin/main",
        "project": PROJECT,
        "env": _ci(proposals.env),
    }
    p = proposals
    assert find_overlaps(p.config, p.clone, my_paths=[], **kwargs) == []
    # Global proposals only meet global proposals: none here.
    assert find_overlaps(p.config, p.clone, my_paths=["x"], **{**kwargs, "project": None}) == []
    # A git failure (the remote is gone) is a note whose text holds no token.
    git_bytes("remote", "set-url", "origin", str(p.clone / "missing"), cwd=p.clone, env=p.env)
    found = find_overlaps(p.config, p.clone, my_paths=[f"{STEERING}/python.md"], **kwargs)
    assert [(f.level, f.message.split(":")[0]) for f in found] == [
        ("note", "overlap check skipped")
    ]
    assert git_text("rev-parse", "origin/main", cwd=p.clone, env=p.env) == p.base
