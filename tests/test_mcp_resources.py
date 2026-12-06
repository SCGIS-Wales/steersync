"""MCP resources, prompts, server instructions and error texts, through the in-process client."""

import asyncio
import json
import re
import sys
import types
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp import types as mcp_types
from mcp.server.mcpserver.exceptions import ResourceError

from steersync import backups, mcp_plans, mcp_resources, mcp_server, sync
from steersync.errors import (
    ClientTooOldError,
    ConfigError,
    GitError,
    GitLabError,
    LimitExceededError,
    LintError,
    LockTimeoutError,
    SteersyncError,
    SyncConflictError,
    UnsafePathError,
)
from steersync.steering import ChangePlan
from tests.conftest import PROJECT_SLUG


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def session(action: Callable[[Client], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        async with Client(mcp_server.build_server()) as client:
            return await action(client)

    return asyncio.run(run())


def read(uri: str) -> Any:
    result = session(lambda c: c.read_resource(uri))
    content = result.contents[0]
    assert isinstance(content, mcp_types.TextResourceContents)
    assert content.mime_type == "application/json"
    return json.loads(content.text)


def test_resources_and_templates_are_listed() -> None:
    resources = session(lambda c: c.list_resources()).resources
    assert {str(r.uri) for r in resources} == {
        "steersync://collections",
        "steersync://status",
        "steersync://rules",
    }
    assert all(r.mime_type == "application/json" and r.description for r in resources)
    templates = session(lambda c: c.list_resource_templates()).resource_templates
    assert [t.uri_template for t in templates] == ["steersync://effective/{collection}{?cwd}"]


def test_read_collections_and_status(in_project: Path) -> None:
    collections = read("steersync://collections")
    assert collections["workspace"] == str(in_project.resolve())
    assert "steering" in {c["name"] for c in collections["collections"]}
    status = read("steersync://status")
    assert status["project"] == PROJECT_SLUG
    assert status["workspace"]["steering"]["delete"] == ["python.md"]
    assert "global" in status


def test_read_effective_files(in_project: Path, tmp_path: Path) -> None:
    session(lambda c: c.call_tool("pull_kiro_config", {}))
    steering = in_project / ".kiro" / "steering"
    (steering / "local.md").write_text("# Local\n\nRules.\n")
    (steering / "python.md").write_text("# Changed\n\nRules.\n")
    report = read("steersync://effective/steering")
    assert report["collection"] == "steering"
    assert report["remote_commit"]
    states = {(f["scope"], f["relative"]): f["state"] for f in report["files"]}
    assert states[("workspace", "python.md")] == "differs"
    assert states[("workspace", "local.md")] == "local-only"
    assert states[("global", "rules.md")] == "same"
    paths = {f["path"] for f in report["files"] if f["scope"] == "workspace"}
    assert str(steering / "local.md") in {str(Path(p)) for p in paths}
    # cwd selects another directory: outside a repository only global files remain.
    outside = read(f"steersync://effective/steering?cwd={tmp_path}")
    assert outside["workspace"] is None
    assert {f["scope"] for f in outside["files"]} == {"global"}


def test_effective_without_a_project_lists_local_files(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steering = in_project / ".kiro" / "steering"
    steering.mkdir(parents=True)
    (steering / "a.md").write_text("# A\n")
    monkeypatch.setattr(sync, "resolve_project", lambda *a, **k: None)
    report = mcp_resources.effective("steering")
    workspace = [f for f in report.files if f.scope == "workspace"]
    assert [(f.relative, f.state) for f in workspace] == [("a.md", "unknown")]


def test_resource_errors_name_the_next_command(in_project: Path) -> None:
    with pytest.raises(ResourceError) as caught:
        asyncio.run(mcp_server.build_server().read_resource("steersync://effective/nope"))
    message = str(caught.value)
    assert "configuration error (steersync exit code 2)" in message
    assert "unknown collection(s): nope" in message
    assert "steersync config validate" in message


def test_plan_states() -> None:
    plan = ChangePlan(
        add=("new.md",),
        update=("up.md",),
        delete=("gone.md",),
        conflict=("both.md",),
        unchanged=("same.md",),
        local_only=("mine.md",),
    )
    assert mcp_resources._workspace_states(plan) == {
        "new.md": "local-only",
        "up.md": "differs",
        "same.md": "same",
    }
    assert mcp_resources._global_states(plan) == {
        "up.md": "differs",
        "gone.md": "differs",
        "both.md": "differs",
        "same.md": "same",
        "mine.md": "local-only",
    }


def test_rules_resource_falls_back_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "steersync.rule_docs", None)  # import raises ImportError
    assert read("steersync://rules") == {"rules": []}


def test_rules_resource_reads_rule_docs() -> None:
    rules = {r["id"]: r for r in read("steersync://rules")["rules"]}
    assert rules["encoding-utf8"]["severity"] == "error"
    assert rules["encoding-utf8"]["summary"]
    assert "forbidden-*" in rules
    assert any(r["fixes"] for r in rules.values())


def test_rules_resource_skips_missing_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("steersync.rule_docs")
    module.RULES = {"b": types.SimpleNamespace(summary="B"), "a": types.SimpleNamespace()}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "steersync.rule_docs", module)
    assert mcp_resources.rule_summaries() == [
        {"id": "a", "severity": "", "summary": "", "fixes": []},
        {"id": "b", "severity": "", "summary": "B", "fixes": []},
    ]


def test_prompts_are_listed_and_render() -> None:
    prompts = {p.name: p for p in session(lambda c: c.list_prompts()).prompts}
    assert set(prompts) == {"review-steering", "create-skill", "explain-lint-finding"}
    assert [a.name for a in prompts["create-skill"].arguments or []] == ["name", "purpose"]
    assert all(a.required and a.description for p in prompts.values() for a in p.arguments or [])

    def text(name: str, arguments: dict[str, str]) -> str:
        result = session(lambda c: c.get_prompt(name, arguments))
        content = result.messages[0].content
        assert isinstance(content, mcp_types.TextContent)
        return content.text

    review = text("review-steering", {"path": ".kiro/steering/api.md"})
    assert ".kiro/steering/api.md" in review
    assert "validate_kiro_config" in review
    skill = text("create-skill", {"name": "release-notes", "purpose": "Draft release notes."})
    assert ".kiro/skills/release-notes/SKILL.md" in skill
    assert "Draft release notes." in skill
    assert "validate_kiro_config" in skill
    explain = text("explain-lint-finding", {"rule_id": "encoding-utf8"})
    assert "steersync://rules" in explain
    assert "encoding-utf8" in explain


def test_instructions_order_names_real_tools() -> None:
    order = mcp_server.SERVER_INSTRUCTIONS.split("Order:")[1].split("Resources")[0]
    names = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", order)) - {"dry_run", "plan_id", "stale_plan"}
    assert names <= set(mcp_server.TOOL_SPECS)
    assert {"push_kiro_config", "diff_kiro_config", "apply_fixes", "propose_fixes"} <= names
    assert {"apply_plan", "pull_kiro_config"} <= names
    for uri in ("steersync://collections", "steersync://status", "steersync://rules"):
        assert uri in mcp_server.SERVER_INSTRUCTIONS


@pytest.mark.parametrize(
    ("error", "words", "code", "command"),
    [
        (mcp_plans.StalePlanError("stale_plan: x"), "stale plan", 1, "steersync setup"),
        (ConfigError("x"), "configuration error", 2, "steersync config validate"),
        (GitError("x"), "git error", 3, "steersync doctor"),
        (LintError("x"), "lint error", 4, "steersync lint"),
        (SyncConflictError("x"), "sync conflict", 5, "steersync pull"),
        (UnsafePathError("x"), "unsafe path", 6, "steersync config collections"),
        (LimitExceededError("x"), "limit exceeded", 7, "steersync config show"),
        (LockTimeoutError("x"), "lock timeout", 8, "steersync fleet doctor"),
        (GitLabError("x"), "GitLab error", 9, "steersync doctor"),
        (backups.BackupError("x"), "backup error", 5, "steersync restore --list"),
        (ClientTooOldError("x"), "steersync too old", 10, "uv tool upgrade steersync"),
        (SteersyncError("x"), "steersync error", 1, "steersync doctor"),
        (FileNotFoundError("x"), "file system error", 1, "steersync doctor"),
        (ValueError("x"), "internal error", 1, "report the error"),
    ],
)
def test_describe_error(error: BaseException, words: str, code: int, command: str) -> None:
    text = mcp_server.describe_error(error)
    assert text.startswith(f"{words} (steersync exit code {code}): ")
    assert "x" in text
    assert command in text


def test_describe_error_names_an_empty_reason() -> None:
    assert ": GitError." in mcp_server.describe_error(GitError())


def test_every_error_class_has_a_guide() -> None:
    def subclasses(cls: type[SteersyncError]) -> set[type[SteersyncError]]:
        found: set[type[SteersyncError]] = {cls}
        for child in cls.__subclasses__():
            found |= subclasses(child)
        return found

    for cls in subclasses(SteersyncError):
        if cls.__module__.startswith("steersync"):
            # A subclass is covered by its nearest guided ancestor when it keeps that
            # ancestor's exit code (ScaffoldError is a ConfigError, exit 2).
            guided = next((c for c in cls.__mro__ if c in mcp_server.ERROR_GUIDE), None)
            same_code = guided is not None and getattr(guided, "exit_code", None) == cls.exit_code
            assert cls in mcp_server.ERROR_GUIDE or same_code or cls.exit_code == 1, cls


def test_tool_errors_use_the_table(
    in_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = session(lambda c: c.call_tool("validate_kiro_config", {}))
    assert result.is_error
    text = result.content[0]
    assert isinstance(text, mcp_types.TextContent)
    assert "steersync error (steersync exit code 1): not inside a git" in text.text
    assert text.text.endswith("run: steersync doctor")
