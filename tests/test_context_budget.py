"""steersync budget: estimated tokens, what loads on every request, and the flags."""

import json
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from steersync import cli_budget
from steersync.context_budget import (
    Entry,
    Limits,
    Scope,
    agent_entry,
    agents_md_entry,
    entries,
    estimate_tokens,
    is_counted,
    over_budget,
    skill_entry,
    steering_entry,
    to_json,
    tokens_text,
)


def test_estimate_is_characters_over_four_rounded_up() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("abcdef", 3) == 2
    assert tokens_text(1234) == "~1,234 tokens (estimate: characters / 4)"
    assert tokens_text(5, Limits(chars_per_token=3)) == "~5 tokens (estimate: characters / 3)"


@pytest.mark.parametrize(
    ("text", "loading"),
    [
        ("# Rules\n", "always"),
        ("---\ninclusion: always\n---\n# Rules\n", "always"),
        ("\n---\ninclusion: manual\n---\n# Leading blank: Kiro loads it always\n", "always"),
        ("---\ninclusion: manual\n---\n# Rules\n", "on demand"),
        ('---\ninclusion: fileMatch\nfileMatchPattern: "*.py"\n---\n# Rules\n', "on demand"),
        (
            "---\ninclusion: auto\nname: db\ndescription: Use when editing SQL.\n---\n# R\n",
            "metadata",
        ),
    ],
)
def test_steering_loading(text: str, loading: str) -> None:
    entry = steering_entry("s.md", text.encode())
    assert entry.loading == loading
    assert entry.tokens == estimate_tokens(text)
    if loading == "always":
        assert entry.always_tokens == entry.tokens
    elif loading == "on demand":
        assert entry.always_tokens == 0
    else:
        metadata = "name: db\ndescription: Use when editing SQL.\n"
        assert entry.always_tokens == estimate_tokens(metadata)
    assert entry.flags == ()


def test_large_always_steering_is_flagged() -> None:
    big = "# Rules\n\n" + "word " * 2000
    entry = steering_entry("big.md", big.encode())
    assert entry.flags
    assert "consider fileMatch" in entry.flags[0]
    manual = steering_entry("big.md", ("---\ninclusion: manual\n---\n" + big).encode())
    assert manual.flags == ()
    assert steering_entry("big.md", big.encode(), Limits(always_file_tokens=10**6)).flags == ()


def test_skill_metadata_and_size_flags() -> None:
    head = "---\nname: notes\ndescription: Use when releasing.\n---\n"
    small = skill_entry("notes/SKILL.md", (head + "# Notes\n").encode())
    assert small.loading == "metadata"
    assert small.always_tokens == estimate_tokens("name: notes\ndescription: Use when releasing.\n")
    assert small.flags == ()
    long_lines = skill_entry("notes/SKILL.md", (head + "x\n" * 501).encode())
    assert "Agent Skills" in long_lines.flags[0]
    many_tokens = skill_entry("notes/SKILL.md", (head + "x" * 20_004).encode())
    assert "~5,001 tokens" in many_tokens.flags[0]


def test_agents_md_and_agents() -> None:
    agents_md = agents_md_entry("AGENTS.md", b"# Agents\n")
    assert (agents_md.loading, agents_md.always_tokens) == ("always", 3)
    assert agents_md_entry("AGENTS.md", b"x" * 8004).flags
    agent = agent_entry("reviewer.md", b"---\nname: reviewer\n---\n# Reviewer\n")
    assert (agent.loading, agent.always_tokens) == ("on demand", 0)


def test_counted_files() -> None:
    assert is_counted("steering", "a.md")
    assert not is_counted("steering", "a.txt")
    assert is_counted("skill", "notes/SKILL.md")
    assert not is_counted("skill", "notes/references/SKILL.md")
    assert not is_counted("skill", "notes/evals/triggers.json")
    assert is_counted("agents-md", "docs/AGENTS.md")
    assert not is_counted("agents-md", "README.md")
    assert is_counted("agent", "reviewer.md")
    assert not is_counted("agent", "reviewer.json")
    assert not is_counted("agent", "prompts/reviewer.md")
    snapshot = {"b.md": b"# B\n", "a.md": b"# A\n", "c.txt": b"x"}
    assert [e.path for e in entries("steering", snapshot, prefix=".kiro/steering/")] == [
        ".kiro/steering/a.md",
        ".kiro/steering/b.md",
    ]


def test_json_and_budget() -> None:
    scope = Scope(
        "workspace",
        "/w",
        (
            Entry("a.md", "steering", "always", 10, 10, 1),
            Entry("b.md", "steering", "on demand", 7, 0, 1, ("x",)),
        ),
    )
    other = Scope("global", "/g", (Entry("c.md", "steering", "always", 5, 5, 1),))
    assert scope.always_tokens == 10
    assert scope.total_tokens == 17
    assert not over_budget([scope], None)
    assert not over_budget([scope, other], 15)
    assert over_budget([scope, other], 14)
    document = to_json([scope, other], max_always=14)
    assert document["estimate"] == "estimate: characters / 4"
    assert document["always_tokens"] == 15
    assert document["over_budget"] is True
    assert document["scopes"][0]["files"][1]["flags"] == ["x"]


# --- the click command ------------------------------------------------------------------


@click.group()
@click.option("--config", "config_path", default=None)
def group(config_path: str | None) -> None:
    """A throwaway group holding only the command under test."""


group.add_command(cli_budget.budget)

ALWAYS = "---\ninclusion: always\n---\n# Always\n\nBe brief.\n"
MANUAL = "---\ninclusion: manual\n---\n# Manual\n\nOnly when asked.\n"
SKILL = "---\nname: notes\ndescription: Release notes. Use when releasing.\n---\n# Notes\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def in_project(project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    _write(project / ".kiro" / "steering" / "always.md", ALWAYS)
    _write(project / ".kiro" / "steering" / "manual.md", MANUAL)
    _write(project / ".kiro" / "skills" / "notes" / "SKILL.md", SKILL)
    _write(project / ".kiro" / "skills" / "notes" / "evals" / "triggers.json", "{}\n")
    _write(project / ".kiro" / "agents" / "reviewer.md", "# Reviewer\n")
    _write(project / ".kiro" / "agents" / "reviewer.json", "{}\n")
    _write(project / "AGENTS.md", "# Agents\n\nRun the tests.\n")
    _write(project / "docs" / "AGENTS.md", "# Docs\n")
    return project


def invoke(*args: str) -> Any:
    return CliRunner().invoke(group, ["budget", *args])


def test_budget_json(in_project: Path) -> None:
    result = invoke("--json")
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    (scope,) = document["scopes"]
    files = {f["path"]: f for f in scope["files"]}
    assert set(files) == {
        ".kiro/steering/always.md",
        ".kiro/steering/manual.md",
        ".kiro/skills/notes/SKILL.md",
        ".kiro/agents/reviewer.md",
        "AGENTS.md",
        "docs/AGENTS.md",
    }
    assert files[".kiro/steering/always.md"]["loading"] == "always"
    assert files[".kiro/steering/manual.md"]["loading"] == "on demand"
    assert files[".kiro/skills/notes/SKILL.md"]["loading"] == "metadata"
    expected = (
        estimate_tokens(ALWAYS)
        + estimate_tokens("# Agents\n\nRun the tests.\n")
        + estimate_tokens("# Docs\n")
        + files[".kiro/skills/notes/SKILL.md"]["always_tokens"]
    )
    assert scope["always_tokens"] == expected == document["always_tokens"]
    assert document["over_budget"] is False


def test_budget_text(in_project: Path) -> None:
    result = invoke()
    assert result.exit_code == 0, result.output
    assert "workspace" in result.output
    assert "always.md" in result.output
    assert "Loaded on every request (workspace): ~" in result.output
    assert "tokens (estimate: characters / 4)" in result.output


def test_budget_flags_large_files(in_project: Path) -> None:
    _write(in_project / ".kiro" / "steering" / "huge.md", "# Huge\n\n" + "word " * 2000)
    result = invoke()
    assert result.exit_code == 0
    assert "consider fileMatch" in result.output


def test_budget_max_always(in_project: Path) -> None:
    over = invoke("--max-always", "1")
    assert over.exit_code == 4
    assert "over budget" in over.output
    assert invoke("--max-always", "1", "--json").exit_code == 4
    assert invoke("--max-always", "100000").exit_code == 0


def test_budget_global(in_project: Path, env: dict[str, str]) -> None:
    _write(Path(env["HOME"]) / ".kiro" / "steering" / "team.md", ALWAYS)
    result = invoke("--global")
    assert result.exit_code == 0, result.output
    assert "Loaded on every request in total: ~" in result.output
    document = json.loads(invoke("--global", "--json").output)
    names = [scope["scope"] for scope in document["scopes"]]
    assert names == ["workspace", "global"]
    assert [f["path"] for f in document["scopes"][1]["files"]] == ["steering/team.md"]


def test_budget_outside_git(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    outside = tmp_path / "plain"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    assert invoke().exit_code != 0
    result = invoke("--global")
    assert result.exit_code == 0, result.output
    assert "no steering, skills, agents or AGENTS.md files" in result.output


def test_budget_skips_disabled_collections(
    in_project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = config_file.with_name("custom.yaml")
    custom.write_text(config_file.read_text() + "collections:\n  agents-md:\n    enabled: false\n")
    monkeypatch.setenv("STEERSYNC_CONFIG", str(custom))
    document = json.loads(invoke("--json").output)
    assert all("AGENTS.md" not in f["path"] for f in document["scopes"][0]["files"])


def test_prefix_outside_base(tmp_path: Path) -> None:
    assert cli_budget._prefix(tmp_path / "a", tmp_path / "b") == f"{tmp_path / 'a'}/"
    assert cli_budget._prefix(tmp_path, tmp_path) == ""
