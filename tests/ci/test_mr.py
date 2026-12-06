"""steersync ci mr: the merge request gate against real temporary git repositories.

Each test builds a bare "origin" whose ``main`` holds the central tree, clones it, and
commits a proposal on a branch named by ``gitops.build_branch_name`` with git plumbing
(any mode, no work tree). ``origin/main`` in the clone is the target.
"""

import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from click.testing import CliRunner

from steersync import gitops
from steersync.ci import gitio, pipeline
from steersync.ci.ci_config import CiConfig, load_ci_config
from steersync.ci.cli_common import REPORT_FILES
from steersync.ci.kiro_limits import kiro_limit_findings
from steersync.ci.lintgate import lint_changed, local_path
from steersync.ci.model import EXIT_BEHIND, EXIT_DUPLICATE, EXIT_LINT, EXIT_SCOPE, Summary
from steersync.ci.pipeline import MrContext, MrResult, evaluate_mr, run_mr
from steersync.ci.report_json import summary_from_json
from steersync.cli import main
from steersync.config import Config, load_config
from tests.ci.conftest import FileSpec, commit_files, git_bytes, git_text

USER = "jdoe"
PROJECT = "acme/api"
DIGEST = "0123456789abcdef" * 4
STEERING = "projects/acme/api/steering"
SKILLS = "projects/acme/api/skills"
OTHER = "projects/acme/web/steering"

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
TESTING_DOC = (
    '---\ninclusion: fileMatch\nfileMatchPattern: "tests/**"\n---\n# Testing\n\n'
    "Name each pytest test after the behaviour it proves, not the function it calls.\n\n"
    "## Example\n\n```python\ndef test_a_refund_restores_the_balance() -> None: ...\n```\n"
)
SECRET_VALUE = "AKIA" + "ABCDEFGHIJKLMNOP"

BASE_FILES: dict[str, FileSpec] = {
    "steersync-ci.yaml": "version: 1\n",
    "README.md": "# Central Kiro repository\n",
    "global/steering/rules.md": GLOBAL_RULES,
    f"{STEERING}/python.md": PYTHON_DOC,
    f"{OTHER}/web.md": WEB_DOC,
}


class Gate(NamedTuple):
    clone: Path
    origin: Path
    env: dict[str, str]
    config: Config
    base: str
    branch: str

    def propose(self, files: Mapping[str, FileSpec], *, parent: str | None = None) -> str:
        """Commit ``files`` on the proposal branch in the clone; return the head."""
        return commit_files(
            self.clone,
            self.env,
            files,
            parent=parent or self.base,
            ref=f"refs/heads/{self.branch}",
            message="proposal",
        )

    def advance_target(self, files: Mapping[str, FileSpec]) -> str:
        """Commit on origin's main and fetch it into the clone."""
        head = git_text("rev-parse", "refs/heads/main", cwd=self.origin, env=self.env)
        new = commit_files(self.origin, self.env, files, parent=head)
        git_bytes("fetch", "-q", "origin", cwd=self.clone, env=self.env)
        return new

    def context(self, head: str, **changes: Any) -> MrContext:
        ctx = MrContext(
            config=self.config,
            repo=self.clone,
            base=self.base,
            target_ref="origin/main",
            source_branch=self.branch,
            head=head,
            env=self.env,
        )
        return ctx._replace(**changes)

    def run(self, head: str, **changes: Any) -> Summary:
        return run_mr(self.context(head, **changes))

    def evaluate(self, head: str, **changes: Any) -> MrResult:
        return evaluate_mr(self.context(head, **changes))


@pytest.fixture
def gate(make_repo: Callable[..., Path], env: dict[str, str], tmp_path: Path) -> Gate:
    origin = make_repo("origin", bare=True)
    base = commit_files(origin, env, BASE_FILES)
    clone = tmp_path / "clone"
    git_bytes("clone", "-q", str(origin), str(clone), cwd=tmp_path, env=env)
    config = load_config(workspace_root=None, env=env)
    branch = gitops.build_branch_name(config, project=PROJECT, user=USER, content_hash=DIGEST)
    return Gate(clone, origin, env, config, base, branch)


def _checks(summary: Summary) -> dict[str, list[str]]:
    """Gating findings: check -> paths."""
    found: dict[str, list[str]] = {}
    for finding in summary.findings:
        if finding.exit_code:
            found.setdefault(finding.check, []).append(finding.path or ".")
    return found


def test_a_clean_proposal_passes(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    summary = gate.run(head)
    assert _checks(summary) == {}
    assert summary.exit_code == 0
    assert summary.proposal is not None
    assert summary.proposal.project == PROJECT
    assert summary.changed == (f"{STEERING}/testing.md",)
    for check in ("fork", "scope", "layout", "secret", "lint", "kiro-limit", "behind-target"):
        assert check in summary.checks_run
    assert {"merge-conflict", "duplicate-exact", "duplicate-near", "quality"} <= set(
        summary.checks_run
    )
    assert [s.path for s in summary.scores] == [f"{STEERING}/testing.md"]


def test_another_projects_folder_exits_20(gate: Gate) -> None:
    head = gate.propose({f"{OTHER}/extra.md": TESTING_DOC})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_SCOPE
    assert _checks(summary)["scope"] == [f"{OTHER}/extra.md"]


@pytest.mark.parametrize(
    ("path", "spec", "check"),
    [
        (f"{STEERING}/.DS_Store", b"\x00\x00\x00\x01Bud1" + b"\x00" * 32, "junk-file"),
        (f"{STEERING}/link.md", ("120000", "../../../../README.md"), "junk-symlink"),
        (f"{STEERING}/run.md", ("100755", TESTING_DOC), "junk-executable"),
        (f"{STEERING}/logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "layout"),
        (f"{STEERING}/data.md", b"\x7fELF" + b"\x00" * 32, "junk-binary"),
    ],
)
def test_junk_exits_20(gate: Gate, path: str, spec: FileSpec, check: str) -> None:
    head = gate.propose({path: spec})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_SCOPE
    assert path in _checks(summary)[check]


def test_a_secret_is_reported_without_its_value(gate: Gate) -> None:
    doc = TESTING_DOC + f"\nThe deploy key is {SECRET_VALUE} for now.\n"
    head = gate.propose({f"{STEERING}/testing.md": doc})
    result = gate.evaluate(head)
    summary = result.summary
    assert summary.exit_code == EXIT_SCOPE
    secrets = [f for f in summary.findings if f.check == "secret"]
    assert secrets
    assert all(f.secret for f in secrets)
    assert SECRET_VALUE not in json.dumps([f._asdict() for f in summary.findings])
    assert not any(f.check == "lint" and "forbidden" in f.message for f in summary.findings)
    assert result.fixes == ()  # a file with a secret is never offered a fix


def test_a_crlf_file_exits_4_with_the_fix_command(gate: Gate) -> None:
    crlf = TESTING_DOC.replace("\n", "\r\n")
    head = gate.propose({f"{STEERING}/testing.md": crlf})
    result = gate.evaluate(head)
    assert result.summary.exit_code == EXIT_LINT
    lint = [f for f in result.summary.findings if f.check == "lint"]
    assert lint
    assert "steersync lint --fix .kiro/steering/testing.md" in lint[0].message
    assert "file-eol" in lint[0].message
    assert [fix.path for fix in result.fixes] == [f"{STEERING}/testing.md"]
    assert result.fixes[0].diff.startswith("--- a/.kiro/steering/testing.md")


def test_a_project_file_identical_to_a_global_file_exits_22(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/rules.md": GLOBAL_RULES})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_DUPLICATE
    exact = [f for f in summary.findings if f.check == "duplicate-exact"]
    assert "global/steering/rules.md" in exact[0].message
    assert "delete the project copy" in exact[0].message


def test_a_proposal_behind_the_target_exits_21(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    gate.advance_target({f"{OTHER}/web.md": WEB_DOC + "\nKeep bundles small.\n"})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_BEHIND
    behind = [f for f in summary.findings if f.check == "behind-target"]
    assert pipeline.REBASE_HINT in behind[0].message
    assert not [f for f in summary.findings if f.check == "merge-conflict"]


def test_behind_is_allowed_when_configured(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    gate.advance_target({f"{OTHER}/web.md": WEB_DOC + "\nKeep bundles small.\n"})
    relaxed = load_ci_config("staleness:\n  require_up_to_date: false\n")
    summary = gate.run(head, ci_config=relaxed)
    assert summary.exit_code == 0
    assert "behind-target" not in summary.checks_run


def test_a_conflicting_proposal_names_the_paths(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/python.md": PYTHON_DOC + "\nPin every dependency.\n"})
    gate.advance_target({f"{STEERING}/python.md": PYTHON_DOC + "\nUse uv for installs.\n"})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_BEHIND
    assert _checks(summary)["merge-conflict"] == [f"{STEERING}/python.md"]


def test_a_fork_merge_request_is_rejected(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    env = {**gate.env, "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "42", "CI_PROJECT_ID": "7"}
    summary = gate.run(head, env=env)
    assert summary.exit_code == EXIT_SCOPE
    assert summary.checks_run == ("fork",)
    assert [f.check for f in summary.findings] == ["fork"]
    same = {**gate.env, "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": "7", "CI_PROJECT_ID": "7"}
    assert gate.run(head, env=same).exit_code == 0


def test_configuration_changed_in_the_proposal_is_ignored(gate: Gate) -> None:
    gate.advance_target({"steersync-ci.yaml": "version: 1\nquality:\n  mode: gate\n"})
    target = git_text("rev-parse", "origin/main", cwd=gate.clone, env=gate.env)
    head = gate.propose(
        {
            "steersync-ci.yaml": "version: 1\nquality:\n  mode: advisory\n",
            f"{STEERING}/testing.md": TESTING_DOC,
        },
        parent=target,
    )
    loaded = pipeline.load_target_ci_config(gate.config, gate.clone, "origin/main", gate.env)
    assert loaded.quality.mode == "gate"
    # A proposal branch may not touch the root file at all.
    summary = gate.run(head, base=target, ci_config=loaded)
    assert "steersync-ci.yaml" in _checks(summary)["scope"]


def test_target_without_configuration_uses_the_defaults(gate: Gate) -> None:
    gate.advance_target({"steersync-ci.yaml": None})
    loaded = pipeline.load_target_ci_config(gate.config, gate.clone, "origin/main", gate.env)
    assert loaded == CiConfig()


def test_a_skill_over_the_kiro_limits_exits_4(gate: Gate) -> None:
    description = "Use when deploying. " + "x" * 1100
    body = "\n".join(f"Step {i}." for i in range(520))
    skill = f"---\nname: deploy\ndescription: {description}\n---\n# Deploy\n\n{body}\n"
    head = gate.propose({f"{SKILLS}/deploy/SKILL.md": skill})
    summary = gate.run(head)
    assert summary.exit_code == EXIT_LINT
    limits = [f.message for f in summary.findings if f.check == "kiro-limit"]
    assert any("1024" in m for m in limits)
    assert any("500" in m for m in limits)


def test_quality_gate_fails_low_grades(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    strict = load_ci_config("quality:\n  mode: gate\n  fail_below_grade: A\n")
    summary = gate.run(head, ci_config=strict)
    assert summary.exit_code == EXIT_LINT
    assert _checks(summary)["quality"] == [f"{STEERING}/testing.md"]


def test_advisory_findings_do_not_fail(gate: Gate) -> None:
    near = PYTHON_DOC.replace("ruff", "black")
    head = gate.propose({f"{STEERING}/python-black.md": near})
    summary = gate.run(head)
    assert summary.exit_code == 0
    assert any(f.check == "duplicate-near" for f in summary.findings)
    score = summary.scores[0]
    assert score.signals["uniqueness_near"] == 0


def test_exact_duplicates_off_are_not_checked(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/rules.md": GLOBAL_RULES})
    summary = gate.run(head, ci_config=load_ci_config("duplicates:\n  exact: 'off'\n"))
    assert summary.exit_code == 0
    assert "duplicate-exact" not in summary.checks_run


def test_a_global_proposal_lints_with_home_paths(gate: Gate, env: dict[str, str]) -> None:
    branch = gitops.build_branch_name(gate.config, project="global", user=USER, content_hash=DIGEST)
    crlf = TESTING_DOC.replace("\n", "\r\n")
    head = commit_files(
        gate.clone,
        env,
        {"global/steering/testing.md": crlf},
        parent=gate.base,
        ref=f"refs/heads/{branch}",
    )
    result = gate.evaluate(head, source_branch=branch)
    assert result.summary.proposal is not None
    assert result.summary.proposal.scope == "global"
    lint = [f for f in result.summary.findings if f.check == "lint"]
    assert "steersync lint --fix ~/.kiro/steering/testing.md" in lint[0].message
    assert result.fixes[0].diff.startswith("--- a/~/.kiro/steering/testing.md")


def test_deleted_files_and_unknown_branches(gate: Gate) -> None:
    head = gate.propose({f"{STEERING}/python.md": None})
    summary = gate.run(head, source_branch="feature/cleanup")
    assert summary.proposal is None
    assert summary.exit_code == 0
    assert summary.changed == (f"{STEERING}/python.md",)
    assert summary.scores == ()


def test_lint_errors_name_the_rule_and_the_command(gate: Gate) -> None:
    broken = "---\ninclusion: fileMatch\n---\n# Broken\n\nMatch nothing in particular here.\n"
    head = gate.propose({f"{STEERING}/broken.md": broken})
    result = gate.evaluate(head)
    assert result.summary.exit_code == EXIT_LINT
    lint = [f for f in result.summary.findings if f.check == "lint"]
    assert lint
    assert all("steersync lint --fix .kiro/steering/broken.md" in f.message for f in lint)
    assert {f.path for f in result.lint.findings} == {f"{STEERING}/broken.md"}
    assert result.summary.scores[0].signals["schema"] == 0


def test_warnings_below_the_fail_level_only_reach_the_sarif(gate: Gate) -> None:
    doc = TESTING_DOC + "\n#### Deep heading\n\nKeep fixtures small.\n"
    head = gate.propose({f"{STEERING}/testing.md": doc})
    result = gate.evaluate(head)
    assert result.summary.exit_code == 0, _checks(result.summary)
    assert any(f.severity == "warning" for f in result.lint.findings)
    assert not [f for f in result.summary.findings if f.check == "lint"]


def test_blobs_bytes_of_nothing(gate: Gate) -> None:
    assert gitio.blobs_bytes(gate.config, gate.clone, [], gate.env) == {}


def test_agent_resource_limits_map_to_kiro_limit(gate: Gate) -> None:
    files: dict[str, FileSpec] = {
        f"{STEERING}/ref/r{i:02}.md": f"# Reference {i}\n\nItem {i} of the set.\n"
        for i in range(33)
    }
    gate_base = gate.advance_target(files)
    agent = (
        '{"name": "api", "description": "API helper agent", '
        '"resources": ["file://.kiro/steering/ref/*.md"]}\n'
    )
    head = gate.propose({"projects/acme/api/agents/api.json": agent}, parent=gate_base)
    summary = gate.run(head, base=gate_base)
    limits = [f for f in summary.findings if f.check == "kiro-limit"]
    assert any("agent-resource-budget" in f.message for f in limits)
    assert summary.exit_code == EXIT_LINT


def test_kiro_limit_helper_bytes_chars_and_binary() -> None:
    config = load_config(workspace_root=None, env={})
    big = b"a" * (1_048_576 + 1)
    found = kiro_limit_findings("x.md", big, config.lint)
    assert {f.check for f in found} == {"kiro-limit"}
    assert len(found) == 2  # over 1 MiB and over 50,000 characters
    assert kiro_limit_findings("x.bin", b"\xff\xfe" * 10, config.lint) == []


def test_local_paths_of_central_files(gate: Gate) -> None:
    config = gate.config
    assert local_path(f"{STEERING}/a.md", config) == ".kiro/steering/a.md"
    assert local_path("global/steering/a.md", config) == "~/.kiro/steering/a.md"
    assert local_path("projects/acme/api/agents-md/AGENTS.md", config) == "AGENTS.md"
    assert local_path("README.md", config) is None
    assert lint_changed(config, {"README.md": b"# x\n"}, {}).findings == ()


@pytest.mark.benchmark
def test_r16_fifty_files_over_a_large_tree_is_fast(gate: Gate, tmp_path: Path) -> None:
    """The whole ``mr:check`` job (the command, every report) for 50 files.

    R16 allows two minutes for the pipeline on a warm cache; this leaves room for the
    image, ``uvx`` and the clone.
    """
    tree: dict[str, FileSpec] = {}
    for project in range(10):
        for doc in range(50):
            words = " ".join(f"term{project}x{doc}y{k}" for k in range(30))
            tree[f"projects/acme/p{project}/steering/doc{doc:02}.md"] = (
                f"# Document {doc}\n\nFollow rule {doc} of project {project}: {words}.\n"
            )
    target = gate.advance_target(tree)
    proposal: dict[str, FileSpec] = {}
    for doc in range(50):
        words = " ".join(f"word{doc}z{k}" for k in range(40))
        proposal[f"{STEERING}/topic{doc:02}.md"] = (
            f'---\ninclusion: fileMatch\nfileMatchPattern: "src/m{doc}/**"\n---\n'
            f"# Topic {doc}\n\nApply these rules to module {doc}: {words}.\n"
        )
    head = gate.propose(proposal, parent=target)
    out = tmp_path / "reports"
    args = ["--base", target, "--target-ref", "origin/main", "--source-branch", gate.branch]
    args += ["--head", head, "--repo", str(gate.clone), "--out", str(out)]
    started = time.perf_counter()
    result = CliRunner().invoke(main, ["ci", "mr", *args], env=gate.env)
    elapsed = time.perf_counter() - started
    print(f"R16: 50 changed files over a {len(tree) + len(BASE_FILES)} file tree: {elapsed:.2f}s")
    summary = summary_from_json((out / "summary.json").read_text(encoding="utf-8"))
    assert len(summary.changed) == 50
    assert result.exit_code == 0, _checks(summary)
    for name in REPORT_FILES:
        assert (out / name).is_file(), name
    assert elapsed < 30


# ---------------------------------------------------------------- the command line


def test_cli_writes_every_report(gate: Gate, tmp_path: Path) -> None:
    head = gate.propose({f"{STEERING}/testing.md": TESTING_DOC})
    out = tmp_path / "reports"
    result = CliRunner().invoke(
        main,
        [
            "ci",
            "mr",
            "--repo",
            str(gate.clone),
            "--head",
            head,
            "--out",
            str(out),
        ],
        env={
            "CI_MERGE_REQUEST_DIFF_BASE_SHA": gate.base,
            "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
            "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": gate.branch,
        },
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("kiro gate: passed")
    for name in REPORT_FILES:
        assert (out / name).is_file(), name
    summary = json.loads((out / "summary.json").read_text("utf-8"))
    assert summary["exit_code"] == 0
    junit = ET.fromstring((out / "junit.xml").read_text("utf-8"))  # noqa: S314
    assert junit.get("failures") == "0"
    assert isinstance(json.loads((out / "gl-code-quality.json").read_text("utf-8")), list)
    assert json.loads((out / "lint.sarif").read_text("utf-8"))["version"] == "2.1.0"
    scores = json.loads((out / "scores.json").read_text("utf-8"))
    assert scores["files"][0]["path"] == f"{STEERING}/testing.md"
    assert "No duplicates found." in (out / "duplicates.md").read_text("utf-8")
    assert (out / "fixes.diff").read_text("utf-8") == ""


def test_cli_reports_failures_fixes_and_duplicates(gate: Gate, tmp_path: Path) -> None:
    crlf = TESTING_DOC.replace("\n", "\r\n")
    head = gate.propose(
        {
            f"{STEERING}/testing.md": crlf,
            f"{STEERING}/rules.md": GLOBAL_RULES,
            f"{STEERING}/python-black.md": PYTHON_DOC.replace("ruff", "black"),
        }
    )
    out = tmp_path / "out"
    result = CliRunner().invoke(
        main,
        [
            "ci",
            "mr",
            "--base",
            gate.base,
            "--target-ref",
            "origin/main",
            "--source-branch",
            gate.branch,
            "--head",
            head,
            "--repo",
            str(gate.clone),
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == EXIT_LINT, result.output
    lines = result.output.splitlines()
    assert lines[-1] == "kiro gate: failed (exit 4: lint, format or Kiro limit errors)"
    assert any("run: steersync lint --fix .kiro/steering/testing.md" in line for line in lines)
    assert any(line.startswith("pending fixes for") for line in lines)
    assert any("advisory finding(s)" in line for line in lines)
    duplicates = (out / "duplicates.md").read_text("utf-8")
    assert "## Exact duplicates" in duplicates
    assert "(gating)" in duplicates
    assert "## Near duplicates (advisory)" in duplicates
    assert (out / "fixes.diff").read_text("utf-8").startswith("--- a/.kiro/steering/testing.md")
    sarif = json.loads((out / "lint.sarif").read_text("utf-8"))
    assert sarif["runs"][0]["results"] == [] or all(
        r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].startswith("projects/")
        for r in sarif["runs"][0]["results"]
    )


def test_cli_reads_the_configuration_from_the_target(gate: Gate, tmp_path: Path) -> None:
    gate.advance_target({"steersync-ci.yaml": "version: 1\nduplicates:\n  exact: gate\n"})
    target = git_text("rev-parse", "origin/main", cwd=gate.clone, env=gate.env)
    head = gate.propose(
        {
            "steersync-ci.yaml": "version: 1\nduplicates:\n  exact: 'off'\n",
            f"{STEERING}/rules.md": GLOBAL_RULES,
        },
        parent=target,
    )
    args = ["--base", target, "--target-ref", "origin/main", "--source-branch", "feature/x"]
    args += ["--head", head, "--repo", str(gate.clone), "--out", str(tmp_path / "r")]
    result = CliRunner().invoke(main, ["ci", "mr", *args])
    assert result.exit_code == EXIT_DUPLICATE, result.output
    assert "duplicate-exact: projects/acme/api/steering/rules.md" in result.output


def test_cli_invalid_target_configuration_fails_cleanly(gate: Gate, tmp_path: Path) -> None:
    gate.advance_target({"steersync-ci.yaml": "version: 9\n"})
    args = ["--base", gate.base, "--target-ref", "origin/main", "--source-branch", gate.branch]
    args += ["--repo", str(gate.clone), "--out", str(tmp_path / "r")]
    result = CliRunner().invoke(main, ["ci", "mr", *args])
    assert result.exit_code == 2
    assert "steersync-ci.yaml" in result.output
    assert not (tmp_path / "r").exists()


def test_cli_unknown_ref_is_a_git_error(gate: Gate, tmp_path: Path) -> None:
    args = ["--base", gate.base, "--target-ref", "origin/nope", "--source-branch", gate.branch]
    args += ["--repo", str(gate.clone), "--out", str(tmp_path / "r")]
    result = CliRunner().invoke(main, ["ci", "mr", *args])
    assert result.exit_code == 3
    assert "does not name a commit" in result.output


def test_cli_non_utf8_target_configuration(gate: Gate, tmp_path: Path) -> None:
    gate.advance_target({"steersync-ci.yaml": b"version: 1\n\xff\xfe\n"})
    args = ["--base", gate.base, "--target-ref", "origin/main", "--source-branch", gate.branch]
    args += ["--repo", str(gate.clone), "--out", str(tmp_path / "r")]
    result = CliRunner().invoke(main, ["ci", "mr", *args])
    assert result.exit_code == 2
    assert "not UTF-8" in result.output


def test_cli_never_prints_or_writes_a_secret(gate: Gate, tmp_path: Path) -> None:
    doc = TESTING_DOC + f"\nThe deploy key is {SECRET_VALUE} for now.\n"
    head = gate.propose({f"{STEERING}/testing.md": doc.replace("\n", "\r\n")})
    out = tmp_path / "r"
    args = ["--base", gate.base, "--target-ref", "origin/main", "--source-branch", gate.branch]
    args += ["--head", head, "--repo", str(gate.clone), "--out", str(out)]
    result = CliRunner().invoke(main, ["ci", "mr", *args])
    assert result.exit_code == EXIT_SCOPE, result.output
    assert f"secret: {STEERING}/testing.md:" in result.output
    assert SECRET_VALUE not in result.output
    for name in REPORT_FILES:
        assert SECRET_VALUE not in (out / name).read_text("utf-8"), name
