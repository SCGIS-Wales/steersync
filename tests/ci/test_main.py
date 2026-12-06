"""steersync ci main, ci catalogue and ci open-issue: the default branch (R13).

The central repository is a real temporary repository whose ``main`` is built with git
plumbing (``commit_files``); the commands are invoked as click command objects, so these
tests do not depend on where the lead registers them.
"""

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from steersync import gitlab
from steersync.ci.catalogue import (
    build_catalogue,
    describe,
    last_commits,
    render_index_json,
    render_index_markdown,
)
from steersync.ci.ci_config import load_ci_config
from steersync.ci.cli_common import REPORT_FILES
from steersync.ci.cli_main import (
    catalogue_command,
    issue_body,
    main_command,
    open_issue_command,
)
from steersync.ci.model import EXIT_DUPLICATE, EXIT_LINT, EXIT_SCOPE, Summary
from steersync.ci.pipeline import MainContext, evaluate_main, run_main
from steersync.config import Config, load_config
from steersync.errors import GitLabError
from tests.ci.conftest import FileSpec, commit_files

GLOBAL_RULES = (
    "---\ninclusion: always\n---\n# Global rules\n\n"
    "Write every commit message in the imperative mood and keep the subject short.\n"
)
PYTHON_DOC = (
    '---\ninclusion: fileMatch\nfileMatchPattern: "**/*.py"\n---\n# Python\n\n'
    "Format Python code with ruff and type check it with mypy in strict mode.\n"
)
WEB_DOC = (
    '---\ninclusion: fileMatch\nfileMatchPattern: "**/*.ts"\n---\n# Web\n\n'
    "Run the TypeScript compiler in strict mode before every merge request.\n"
)
SKILL_DOC = (
    "---\nname: release\ndescription: Use when cutting a release of the service.\n---\n"
    "# Release the service\n\nTag the commit, then publish the package.\n"
)
AGENT_JSON = '{\n  "name": "reviewer",\n  "description": "Reviews merge requests."\n}\n'
SECRET_VALUE = "AKIA" + "ABCDEFGHIJKLMNOP"

BASE: dict[str, FileSpec] = {
    "steersync-ci.yaml": "version: 1\n",
    "README.md": "# Central Kiro repository\n",
    "global/steering/rules.md": GLOBAL_RULES,
    "projects/acme/api/steering/python.md": PYTHON_DOC,
    "projects/acme/api/skills/release/SKILL.md": SKILL_DOC,
    "projects/acme/web/steering/web.md": WEB_DOC,
    "projects/acme/web/agents/reviewer.json": AGENT_JSON,
}


@pytest.fixture
def config(env: dict[str, str]) -> Config:
    return load_config(workspace_root=None, env=env)


@pytest.fixture
def central(repo: Path, env: dict[str, str]) -> Callable[..., str]:
    """Commit files on ``main`` of ``repo`` (on top of the previous commit)."""
    state: dict[str, str | None] = {"head": None}

    def commit(files: Mapping[str, FileSpec], message: str = "commit") -> str:
        head = commit_files(repo, env, files, parent=state["head"], message=message)
        state["head"] = head
        return head

    return commit


def _run(config: Config, repo: Path, env: Mapping[str, str], **kwargs: Any) -> Summary:
    return run_main(MainContext(config=config, repo=repo, env=env, **kwargs))


def _gating(summary: Summary) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for finding in summary.findings:
        if finding.exit_code:
            found.setdefault(finding.check, []).append(finding.path or ".")
    return found


def test_a_clean_tree_passes(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    central(BASE)
    summary = _run(config, repo, env)
    assert summary.kind == "main"
    assert summary.exit_code == 0, _gating(summary)
    assert "layout" in summary.checks_run
    assert "duplicate-exact" in summary.checks_run
    assert "scope" not in summary.checks_run
    assert "behind-target" not in summary.checks_run
    assert {s.path for s in summary.scores} == {
        p for p in BASE if p.endswith(".md") and p != "README.md"
    }


@pytest.mark.parametrize(
    ("files", "check", "code"),
    [
        ({"projects/acme/api/steering/.DS_Store": b"\x00\x00\x00\x01Bud1"}, "junk-file", 20),
        ({"projects/acme/api/notes.txt": "x\n"}, "layout", 20),
        ({"projects/acme/api/steering/link.md": ("120000", "python.md")}, "junk-symlink", 20),
        (
            {"projects/acme/api/steering/run.md": ("100755", PYTHON_DOC + "\nMore.\n")},
            "junk-executable",
            20,
        ),
        (
            {"projects/acme/api/steering/keys.md": PYTHON_DOC + f"\nKey {SECRET_VALUE}.\n"},
            "secret",
            EXIT_SCOPE,
        ),
        (
            {"projects/acme/api/steering/crlf.md": WEB_DOC.replace("\n", "\r\n")},
            "lint",
            EXIT_LINT,
        ),
        ({"projects/acme/api/steering/rules.md": GLOBAL_RULES}, "duplicate-exact", 22),
    ],
)
def test_a_broken_main_fails_with_its_code(
    config: Config,
    repo: Path,
    env: dict[str, str],
    central: Callable[..., str],
    files: dict[str, FileSpec],
    check: str,
    code: int,
) -> None:
    central(BASE)
    central(files)
    summary = _run(config, repo, env)
    assert summary.exit_code == code
    path = next(iter(files))
    gating = [f for f in summary.findings if f.check == check and f.exit_code]
    assert any(f.path == path for f in gating), gating
    assert SECRET_VALUE not in json.dumps([f._asdict() for f in summary.findings])


def test_exact_duplicates_are_reported_once_per_group(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    central(BASE)
    central({"projects/acme/api/steering/rules.md": GLOBAL_RULES})
    summary = _run(config, repo, env)
    exact = [f for f in summary.findings if f.check == "duplicate-exact"]
    assert len(exact) == 1
    assert summary.exit_code == EXIT_DUPLICATE
    assert "delete the project copy" in exact[0].message


def test_configuration_comes_from_the_tree_at_head(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    central(BASE)
    central(
        {
            "projects/acme/api/steering/rules.md": GLOBAL_RULES,
            "steersync-ci.yaml": "version: 1\nduplicates:\n  exact: advisory\n",
        }
    )
    assert _run(config, repo, env).exit_code == 0
    explicit = load_ci_config("version: 1\n")
    assert _run(config, repo, env, ci_config=explicit).exit_code == EXIT_DUPLICATE


def test_kiro_limits_over_the_whole_tree(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    body = "\n".join(f"Step {i}." for i in range(520))
    central(BASE)
    central(
        {"global/skills/big/SKILL.md": f"---\nname: big\ndescription: Use when big.\n---\n{body}\n"}
    )
    summary = _run(config, repo, env)
    assert summary.exit_code == EXIT_LINT
    assert "global/skills/big/SKILL.md" in _gating(summary)["kiro-limit"]


# ---------------------------------------------------------------- the catalogue


def test_describe_markdown_json_and_binary() -> None:
    assert describe("a.md", SKILL_DOC.encode())[:2] == (
        "Release the service",
        "Use when cutting a release of the service.",
    )
    no_h1 = (
        b"---\nname: helper\n---\n```\n# not a title\n```\n\nFirst line\nsecond line.\n\nNext.\n"
    )
    assert describe("b.md", no_h1)[:2] == ("helper", "First line second line.")
    long = ("word " * 100).encode()
    assert len(describe("c.md", long)[1]) == 200
    assert describe("c.md", long)[1].endswith("…")
    assert describe("a.json", AGENT_JSON.encode())[:2] == ("reviewer", "Reviews merge requests.")
    assert describe("a.json", b"[1]")[:2] == ("", "")
    assert describe("a.json", b"{oops")[:2] == ("", "")
    assert describe("x.png", None) == ("", "", {})
    assert describe("d.md", b"# T\n\n```\ncode\n```\nafter\n")[:2] == ("T", "after")
    assert describe("e.md", b"# T\nIntro\n```\ncode\n```\n")[:2] == ("T", "Intro")


def test_catalogue_of_a_small_tree(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    first = central(BASE, message="seed")
    second = central(
        {"projects/acme/web/steering/web.md": WEB_DOC + "\nAlso lint.\n"}, message="web"
    )
    catalogue = build_catalogue(MainContext(config=config, repo=repo, env=env))
    assert catalogue.commit == second
    entries = {e.path: e for e in catalogue.entries}
    assert list(entries) == sorted(entries)
    assert "README.md" not in entries
    rules = entries["global/steering/rules.md"]
    assert (rules.scope, rules.project, rules.collection, rules.kind) == (
        "global",
        None,
        "steering",
        "steering",
    )
    assert (rules.title, rules.inclusion, rules.size) == (
        "Global rules",
        "always",
        len(GLOBAL_RULES),
    )
    assert rules.last_commit == first
    assert rules.description.startswith("Write every commit message")
    assert rules.grade is not None
    assert rules.score is not None
    web = entries["projects/acme/web/steering/web.md"]
    assert (web.project, web.inclusion, web.last_commit) == ("acme/web", "fileMatch", second)
    skill = entries["projects/acme/api/skills/release/SKILL.md"]
    assert (skill.kind, skill.inclusion, skill.title) == ("skill", None, "Release the service")
    agent = entries["projects/acme/web/agents/reviewer.json"]
    assert (agent.kind, agent.title, agent.score, agent.grade) == ("agent", "reviewer", None, None)
    assert agent.last_commit_date is not None

    index = json.loads(render_index_json(catalogue))
    assert index["version"] == 1
    assert index["commit"] == second
    assert [f["path"] for f in index["files"]] == sorted(entries)
    assert set(index["files"][0]) == {
        "path",
        "scope",
        "project",
        "collection",
        "kind",
        "title",
        "description",
        "inclusion",
        "size",
        "score",
        "grade",
        "last_commit",
        "last_commit_date",
    }
    markdown = render_index_markdown(catalogue)
    headings = [line for line in markdown.splitlines() if line.startswith("#")]
    assert headings == [
        "# Kiro catalogue",
        "## Global",
        "### steering",
        "## Project acme/api",
        "### skills",
        "### steering",
        "## Project acme/web",
        "### agents",
        "### steering",
    ]
    assert "[global/steering/rules.md](global/steering/rules.md)" in markdown
    # Deterministic: the same commit gives the same bytes.
    again = build_catalogue(MainContext(config=config, repo=repo, env=env))
    assert render_index_json(again) == render_index_json(catalogue)
    assert render_index_markdown(again) == markdown


def test_index_markdown_escapes_cells_and_links(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    central({"projects/acme/api/steering/a b (x).md": "# Pipes | here\n\nA [b] c.\n"})
    catalogue = build_catalogue(MainContext(config=config, repo=repo, env=env))
    markdown = render_index_markdown(catalogue)
    assert (
        "[projects/acme/api/steering/a b (x).md](projects/acme/api/steering/a%20b%20%28x%29.md)"
        in markdown
    )
    assert "Pipes \\| here" in markdown
    empty = render_index_markdown(catalogue._replace(entries=()))
    assert "No Kiro content yet." in empty


def test_last_commits_reads_quoted_paths_in_one_pass(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    first = central({"global/steering/café.md": "# Cafe\n", "README.md": "x\n"})
    second = central({"README.md": "y\n"})
    found = last_commits(config, repo, "HEAD", {"global/steering/café.md", "README.md"}, env)
    assert found["global/steering/café.md"][0] == first
    assert found["README.md"][0] == second


def test_catalogue_command_writes_three_files(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str], tmp_path: Path
) -> None:
    central(BASE)
    out = tmp_path / "public"
    result = CliRunner().invoke(catalogue_command, ["--repo", str(repo), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in out.iterdir()) == ["INDEX.json", "INDEX.md", "scores.json"]
    scores = json.loads((out / "scores.json").read_text("utf-8"))
    assert {f["path"] for f in scores["files"]} >= {"global/steering/rules.md"}
    bad = CliRunner().invoke(catalogue_command, ["--repo", str(repo), "--ref", "nope"])
    assert bad.exit_code == 3


# ---------------------------------------------------------------- ci main


def test_main_command_writes_the_reports(
    repo: Path, env: dict[str, str], central: Callable[..., str], tmp_path: Path
) -> None:
    central(BASE)
    out = tmp_path / "reports"
    result = CliRunner().invoke(main_command, ["--repo", str(repo), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("kiro gate: passed")
    for name in REPORT_FILES:
        assert (out / name).is_file(), name
    assert json.loads((out / "summary.json").read_text("utf-8"))["kind"] == "main"

    central({"projects/acme/api/steering/rules.md": GLOBAL_RULES})
    failed = CliRunner().invoke(main_command, ["--repo", str(repo), "--out", str(out)])
    assert failed.exit_code == EXIT_DUPLICATE
    assert "duplicate-exact" in failed.output


def test_main_command_git_failure(repo: Path, tmp_path: Path) -> None:
    result = CliRunner().invoke(main_command, ["--repo", str(repo), "--out", str(tmp_path)])
    assert result.exit_code == 3  # an empty repository has no HEAD
    assert "steersync: error:" in result.output


@pytest.mark.benchmark
def test_r13_a_large_tree_is_fast(
    config: Config, repo: Path, env: dict[str, str], central: Callable[..., str]
) -> None:
    tree: dict[str, FileSpec] = dict(BASE)
    # 500 files keeps every CI job quick; 2,000 files measured 47-57 s on a laptop.
    for project in range(5):
        for doc in range(100):
            words = " ".join(f"term{project}x{doc}y{k}" for k in range(30))
            tree[f"projects/acme/p{project}/steering/doc{doc:03}.md"] = (
                f'---\ninclusion: fileMatch\nfileMatchPattern: "src/m{doc}/**"\n---\n'
                f"# Document {doc}\n\nFollow rule {doc} of project {project}: {words}.\n"
            )
    central(tree)
    started = time.perf_counter()
    result = evaluate_main(MainContext(config=config, repo=repo, env=env))
    elapsed = time.perf_counter() - started
    print(f"R13: ci main over a {len(tree)} file tree: {elapsed:.2f}s")
    assert result.summary.exit_code == 0, _gating(result.summary)
    assert len(result.summary.scores) == 504
    # Windows runners start processes and git several times slower.
    assert elapsed < (240 if sys.platform == "win32" else 60)


# ---------------------------------------------------------------- open-issue


class FakeGitLab:
    """Answers the issue endpoints from memory and records every request."""

    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.notes: list[tuple[int, str]] = []
        self.requests: list[urllib.request.Request] = []
        self.fail = False

    def __call__(self, request: urllib.request.Request, timeout: int = 0) -> Any:
        del timeout
        self.requests.append(request)
        if self.fail:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)  # type: ignore[arg-type]
        url = urllib.parse.urlsplit(request.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        data = request.data
        body: dict[str, Any] = json.loads(data) if isinstance(data, bytes) else {}
        method = request.get_method()
        if method == "GET" and url.path.endswith("/issues"):
            payload: Any = [i for i in self.issues if query.get("labels") in i["labels"]]
        elif method == "POST" and url.path.endswith("/issues"):
            issue = {**body, "iid": len(self.issues) + 1, "labels": body["labels"].split(",")}
            self.issues.append(issue)
            payload = issue
        elif method == "POST" and url.path.endswith("/notes"):
            iid = int(url.path.split("/")[-2])
            self.notes.append((iid, body["body"]))
            payload = {"id": len(self.notes)}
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


TOKEN = "glpat-test-only-token"
CI_ENV = {
    "CI_API_V4_URL": "https://gitlab.example.test/api/v4",
    "CI_PROJECT_ID": "42",
    "CI_COMMIT_SHA": "a" * 40,
    "CI_DEFAULT_BRANCH": "main",
    "KIRO_GATE_ADMIN_TOKEN": TOKEN,
}


@pytest.fixture
def fake_gitlab(monkeypatch: pytest.MonkeyPatch) -> FakeGitLab:
    fake = FakeGitLab()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


def test_create_or_update_issue_creates_once_then_adds_notes(
    config: Config, fake_gitlab: FakeGitLab
) -> None:
    client = gitlab.client_from_ci_env(CI_ENV, token_env="KIRO_GATE_ADMIN_TOKEN", config=config)
    first = gitlab.create_or_update_issue(client, title="T", body="one", label="x-main-red")
    second = gitlab.create_or_update_issue(client, title="T", body="two", label="x-main-red")
    assert first == second == 1
    assert len(fake_gitlab.issues) == 1
    assert fake_gitlab.issues[0]["description"] == "one"
    assert fake_gitlab.notes == [(1, "two")]
    assert "/projects/42/issues" in fake_gitlab.requests[0].full_url


def test_open_issue_command(
    repo: Path,
    env: dict[str, str],
    central: Callable[..., str],
    fake_gitlab: FakeGitLab,
    tmp_path: Path,
) -> None:
    central({**BASE, "steersync-ci.yaml": "version: 1\nreporting:\n  label_prefix: team-gate\n"})
    out = tmp_path / "reports"
    central({"projects/acme/api/steering/rules.md": GLOBAL_RULES})
    CliRunner().invoke(main_command, ["--repo", str(repo), "--out", str(out)])
    args = [
        "--pipeline",
        "https://gitlab.example.test/p/-/pipelines/7",
        "--repo",
        str(repo),
        "--summary",
        str(out / "summary.json"),
    ]
    runner = CliRunner()
    result = runner.invoke(open_issue_command, args, env=CI_ENV)
    assert result.exit_code == 0, result.output
    assert "issue #1 (team-gate-main-red)" in result.output
    issue = fake_gitlab.issues[0]
    assert issue["labels"] == ["team-gate-main-red"]
    assert issue["title"] == "Kiro gate: the main branch is red"
    assert "pipelines/7" in issue["description"]
    assert "a" * 40 in issue["description"]
    assert "duplicate-exact" in issue["description"]
    again = runner.invoke(open_issue_command, [*args, "--title", "Other"], env=CI_ENV)
    assert again.exit_code == 0, again.output
    assert len(fake_gitlab.issues) == 1
    assert fake_gitlab.notes[0][0] == 1
    assert TOKEN not in result.output + again.output


def test_open_issue_gitlab_failure_exits_9(
    tmp_path: Path, env: dict[str, str], fake_gitlab: FakeGitLab
) -> None:
    fake_gitlab.fail = True
    result = CliRunner().invoke(
        open_issue_command,
        ["--pipeline", "https://gitlab.example.test/p/-/pipelines/8", "--repo", str(tmp_path)],
        env=CI_ENV,
    )
    assert result.exit_code == 9
    assert "default label prefix" in result.output  # not a repository: defaults
    assert TOKEN not in result.output
    missing = CliRunner().invoke(
        open_issue_command,
        ["--pipeline", "u", "--repo", str(tmp_path)],
        env={**CI_ENV, "KIRO_GATE_ADMIN_TOKEN": ""},
    )
    assert missing.exit_code == 9


def test_issue_body_quotes_the_summary(tmp_path: Path) -> None:
    assert "Commit: `unknown`" in issue_body("u", "", tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert "Exit code" not in issue_body("u", "c", tmp_path / "bad.json")
    findings = [
        {"check": "layout", "path": f"p{i}", "level": "error", "message": "m", "exit_code": 20}
        for i in range(25)
    ]
    document = {"kind": "main", "exit_code": 20, "checks_run": [], "findings": findings}
    (tmp_path / "s.json").write_text(json.dumps(document), encoding="utf-8")
    body = issue_body("u", "c", tmp_path / "s.json")
    assert "Exit code 20: 25 gating finding(s), 0 advisory." in body
    assert "and 5 more" in body


def test_create_issue_without_an_iid_fails(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[Any] = [[], {"id": 1}]

    def opener(request: urllib.request.Request, timeout: int = 0) -> _Response:
        del request, timeout
        return _Response(json.dumps(answers.pop(0)).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", opener)
    client = gitlab.client_from_ci_env(CI_ENV, token_env="KIRO_GATE_ADMIN_TOKEN", config=config)
    with pytest.raises(GitLabError, match="created issue"):
        gitlab.create_or_update_issue(client, title="T", body="b", label="l")
