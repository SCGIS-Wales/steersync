import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import interop
from steersync.cli_interop import export_command, import_command
from steersync.config import Config, load_config
from steersync.errors import ConfigError
from steersync.interaction import Interaction
from steersync.lint import LintFinding, LintReport, lint_paths
from steersync.steering import parse_front_matter

CURSOR_GLOBS = '---\ndescription: Python style\nglobs: "src/**/*.py, tests/**/*.py"\nalwaysApply: false\n---\n# Python\n\nUse ruff.\n'
CURSOR_ALWAYS = "---\nalwaysApply: true\n---\nKeep answers short.\n"
CURSOR_AUTO = "---\ndescription: Database migration rules. Use when editing migrations.\n---\n# Migrations\n\nOne change per file.\n"
CURSOR_MANUAL = "---\nalwaysApply: false\n---\n# Manual\n\nOnly when asked.\n"
COPILOT_APPLY = '---\napplyTo: "**/*.ts"\n---\n# TypeScript\n\nPrefer strict mode.\n'
COPILOT_ALL = '---\napplyTo: "**"\n---\n# Everything\n\nBe kind.\n'


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def workspace(project: Path) -> Path:
    _write(project, "CLAUDE.md", "Run the tests before you commit.\n")
    _write(project, ".claude/CLAUDE.md", "# Project notes\n\nUse uv.\n")
    _write(project, ".cursor/rules/python.mdc", CURSOR_GLOBS)
    _write(project, ".cursor/rules/style/short.mdc", CURSOR_ALWAYS)
    _write(project, ".cursor/rules/db-migrations.mdc", CURSOR_AUTO)
    _write(project, ".cursor/rules/manual.mdc", CURSOR_MANUAL)
    _write(project, ".cursorrules", "Write clear code.\n")
    _write(project, ".github/copilot-instructions.md", "# Copilot\n\nExplain changes.\n")
    _write(project, ".github/instructions/typescript.instructions.md", COPILOT_APPLY)
    _write(project, ".github/instructions/all.instructions.md", COPILOT_ALL)
    _write(project, "AGENTS.md", "# Agents\n\nBuild with make.\n")
    return project


def _meta(content: str) -> dict[str, object]:
    return parse_front_matter(content).metadata


def test_source_of() -> None:
    assert interop.source_of("CLAUDE.md") == "claude"
    assert interop.source_of("a/b.mdc") == "cursor"
    assert interop.source_of(".cursorrules") == "cursor"
    assert interop.source_of(".github/x.instructions.md") == "copilot"
    assert interop.source_of("pkg/AGENTS.md") == "agents-md"
    assert interop.source_of("README.md") is None


def test_find_sources(workspace: Path) -> None:
    found = interop.find_sources(workspace)
    assert {(f.source, f.relative) for f in found} == {
        ("claude", "CLAUDE.md"),
        ("claude", ".claude/CLAUDE.md"),
        ("cursor", ".cursor/rules/db-migrations.mdc"),
        ("cursor", ".cursor/rules/manual.mdc"),
        ("cursor", ".cursor/rules/python.mdc"),
        ("cursor", ".cursor/rules/style/short.mdc"),
        ("cursor", ".cursorrules"),
        ("copilot", ".github/copilot-instructions.md"),
        ("copilot", ".github/instructions/all.instructions.md"),
        ("copilot", ".github/instructions/typescript.instructions.md"),
        ("agents-md", "AGENTS.md"),
    }
    assert interop.find_sources(workspace, ("claude",))[0].source == "claude"


def test_conversions_choose_inclusion(workspace: Path) -> None:
    plan = {c.origin: c for c in interop.plan_import(workspace, interop.find_sources(workspace))}
    python = plan[".cursor/rules/python.mdc"]
    assert python.target == "python.md"
    assert python.inclusion == "fileMatch"
    assert _meta(python.content)["fileMatchPattern"] == ["src/**/*.py", "tests/**/*.py"]
    assert plan[".cursor/rules/style/short.mdc"].target == "style-short.md"
    assert plan[".cursor/rules/style/short.mdc"].inclusion == "always"
    auto = plan[".cursor/rules/db-migrations.mdc"]
    assert auto.inclusion == "auto"
    assert _meta(auto.content)["name"] == "db-migrations"
    assert plan[".cursor/rules/manual.mdc"].inclusion == "manual"
    assert plan[".cursorrules"].inclusion == "always"
    ts = plan[".github/instructions/typescript.instructions.md"]
    assert (ts.target, ts.inclusion) == ("typescript.md", "fileMatch")
    assert _meta(ts.content)["fileMatchPattern"] == "**/*.ts"
    assert plan[".github/instructions/all.instructions.md"].inclusion == "always"
    assert plan[".github/copilot-instructions.md"].target == "copilot-instructions.md"
    claude = plan["CLAUDE.md"]
    assert (claude.target, claude.inclusion) == ("claude.md", "always")
    assert claude.content.startswith("---\ninclusion: always\n---\n# Claude\n")
    assert plan[".claude/CLAUDE.md"].target == "claude-2.md"
    assert plan["AGENTS.md"].target == "agents.md"


def test_nested_files_are_scoped_to_their_directory() -> None:
    claude = interop.convert("claude", "services/api/CLAUDE.md", "# API\n\nRules.\n")
    assert claude.target == "claude-services-api.md"
    assert _meta(claude.content)["fileMatchPattern"] == "services/api/**"
    agents = interop.convert("agents-md", "web/AGENTS.md", "Rules.\n")
    assert (agents.target, agents.inclusion) == ("agents-web.md", "fileMatch")


def test_unique_targets_rename_auto_name() -> None:
    first = interop.convert("cursor", ".cursor/rules/db.mdc", CURSOR_AUTO)
    second = interop.convert("cursor", "other/db.mdc", CURSOR_AUTO)
    renamed = interop.unique_targets([first, second])
    assert [c.target for c in renamed] == ["db.md", "db-2.md"]
    assert _meta(renamed[1].content)["name"] == "db-2"


def test_converted_files_pass_the_linter(workspace: Path, tmp_path: Path) -> None:
    config = load_config(env={"HOME": str(tmp_path)})
    out = tmp_path / "steering"
    out.mkdir()
    plan = interop.plan_import(workspace, interop.find_sources(workspace))
    written = []
    for item in plan:
        (out / item.target).write_text(item.content, encoding="utf-8")
        written.append(out / item.target)
    report = lint_paths(written, config.lint, workspace)
    assert report.checked == len(plan)
    assert not report.errors, [f.render() for f in report.errors]


@pytest.fixture
def in_workspace(workspace: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return workspace


def test_import_autodetect_dry_run(in_workspace: Path) -> None:
    result = CliRunner().invoke(import_command, ["--dry-run"])
    assert result.exit_code == 0, result.output
    assert "found rules for: agents-md, claude, copilot, cursor" in result.output
    assert "agents-md collection" in result.output
    assert "+ python.md  (fileMatch, from .cursor/rules/python.mdc)" in result.output
    assert "agents.md" not in result.output
    assert "nothing written" in result.output
    assert not (in_workspace / ".kiro" / "steering").exists()


def test_import_needs_yes_without_a_terminal(in_workspace: Path) -> None:
    result = CliRunner().invoke(import_command, ["--from", "claude"])
    assert result.exit_code != 0
    assert "--yes" in result.output


def test_import_writes_skips_and_forces(in_workspace: Path, config: Config) -> None:
    steering = in_workspace / ".kiro" / "steering"
    steering.mkdir(parents=True)
    (steering / "claude.md").write_text("# Mine\n\nKeep.\n")
    result = CliRunner().invoke(import_command, ["--from", "claude", "--yes"])
    assert result.exit_code == 0, result.output
    assert "claude.md already exists; skipped" in result.output
    assert (steering / "claude.md").read_text() == "# Mine\n\nKeep.\n"
    assert (steering / "claude-2.md").is_file()
    assert "wrote 1 steering file(s)" in result.output
    forced = CliRunner().invoke(import_command, ["--from", "claude", "--yes", "--force"])
    assert "~ claude.md" in forced.output
    assert (steering / "claude.md").read_text().startswith("---\ninclusion: always")
    report = lint_paths([steering], config.lint, in_workspace)
    assert not report.errors


def test_import_all_skipped_writes_nothing(in_workspace: Path) -> None:
    steering = in_workspace / ".kiro" / "steering"
    steering.mkdir(parents=True)
    (steering / "agents.md").write_text("# Mine\n")
    result = CliRunner().invoke(import_command, ["--from", "agents-md", "--yes"])
    assert result.exit_code == 0
    assert "nothing written" in result.output


def test_import_paths_and_confirm(in_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "steersync.cli_interop.resolve_interaction",
        lambda **_: Interaction(True, False, False, False, "text"),
    )
    declined = CliRunner().invoke(import_command, ["AGENTS.md"], input="n\n")
    assert "nothing written" in declined.output
    accepted = CliRunner().invoke(import_command, ["AGENTS.md"], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (in_workspace / ".kiro" / "steering" / "agents.md").is_file()


def test_import_rejects_unknown_and_outside_paths(in_workspace: Path, tmp_path: Path) -> None:
    unknown = CliRunner().invoke(import_command, ["README.md"])
    assert "pass --from" in unknown.output
    outside = tmp_path / "CLAUDE.md"
    outside.write_text("x\n")
    result = CliRunner().invoke(import_command, [str(outside)])
    assert "outside the workspace" in result.output
    forced = CliRunner().invoke(import_command, ["--from", "cursor", "--dry-run", "README.md"])
    assert "+ readme.md  (always, from README.md)" in forced.output


def test_import_reports_lint_errors(in_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    finding = LintFinding("x.md", "fm-yaml", "error", "broken", 1)
    monkeypatch.setattr(
        "steersync.cli_interop.lint_paths", lambda *_, **__: LintReport((finding,), 1)
    )
    result = CliRunner().invoke(import_command, ["--from", "claude", "--yes"])
    assert result.exit_code == 0
    assert "x.md:1: error: [fm-yaml] broken" in result.output
    assert "steersync lint" in result.output


def test_import_nothing_found(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    result = CliRunner().invoke(import_command, [])
    assert "nothing to import" in result.output


# --- export ------------------------------------------------------------------------------


def _kiro(root: Path) -> None:
    _write(
        root,
        ".kiro/steering/product.md",
        "---\ninclusion: always\n---\n# Product\n\n## Goal\n\nShip.\n",
    )
    _write(root, ".kiro/steering/tech.md", "No heading here.\n\n```md\n# not a heading\n```\n")
    _write(
        root,
        ".kiro/steering/python.md",
        '---\ninclusion: fileMatch\nfileMatchPattern: "**/*.py"\n---\n# Py\n',
    )
    _write(
        root,
        ".kiro/skills/release/SKILL.md",
        "---\nname: release\ndescription: Release steps\n---\n# Release\n",
    )
    _write(root, ".kiro/skills/release/scripts/run.sh", "#!/bin/sh\necho hi\n")


def test_power_files_and_secrets(tmp_path: Path) -> None:
    _kiro(tmp_path)
    mcp = tmp_path / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"gl": {"env": {"GITLAB_TOKEN": "${GITLAB_TOKEN}"}}}}))
    files = interop.power_files(
        name="acme-api",
        description="d",
        steering_dir=tmp_path / ".kiro" / "steering",
        skills_dir=tmp_path / ".kiro" / "skills",
        mcp_file=mcp,
    )
    assert set(files) == {
        "plugin.json",
        "dev.kiro/steering/product.md",
        "dev.kiro/steering/python.md",
        "dev.kiro/steering/tech.md",
        "skills/release/SKILL.md",
        "skills/release/scripts/run.sh",
        "mcp.json",
    }
    assert json.loads(files["plugin.json"]) == {
        "name": "acme-api",
        "version": "0.1.0",
        "description": "d",
    }
    mcp.write_text(json.dumps({"mcpServers": {"gl": {"env": {"GITLAB_TOKEN": "glpat-literal"}}}}))
    with pytest.raises(interop.InteropError, match="literal secret"):
        interop.power_files(
            name="x", description="d", steering_dir=tmp_path, skills_dir=None, mcp_file=mcp
        )
    mcp.write_text("{nope")
    with pytest.raises(interop.InteropError, match="not valid JSON"):
        interop.power_files(
            name="x", description="d", steering_dir=tmp_path, skills_dir=None, mcp_file=mcp
        )
    with pytest.raises(interop.InteropError, match="not a JSON object"):
        interop.mcp_for_power([1])


def test_agents_md_joins_always_steering(tmp_path: Path) -> None:
    _kiro(tmp_path)
    text, used = interop.agents_md(tmp_path / ".kiro" / "steering")
    assert used == ["product.md", "tech.md"]
    assert text.startswith("# AGENTS.md\n\nGenerated by steersync export")
    assert "## Product\n\n### Goal" in text
    assert "## Tech\n\nNo heading here." in text
    assert "```md\n# not a heading\n```" in text
    assert "# Py" not in text


def test_export_power_cli(in_workspace: Path, tmp_path: Path) -> None:
    _kiro(in_workspace)
    _write(in_workspace, ".kiro/settings/mcp.json", '{"mcpServers": {}}')
    out = tmp_path / "power"
    dry = CliRunner().invoke(export_command, ["--to", "power", str(out), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "power acme-platform-api 0.1.0" in dry.output
    assert not out.exists()
    result = CliRunner().invoke(export_command, ["--to", "power", str(out)])
    assert result.exit_code == 0, result.output
    assert (out / "dev.kiro" / "steering" / "product.md").is_file()
    assert (out / "mcp.json").is_file()
    again = CliRunner().invoke(export_command, ["--to", "power", str(out), "--name", "x"])
    assert "not empty" in again.output
    forced = CliRunner().invoke(export_command, ["--to", "power", str(out), "--name", "x", "-f"])
    assert forced.exit_code == 0
    assert json.loads((out / "plugin.json").read_text())["name"] == "x"
    file_target = tmp_path / "file"
    file_target.write_text("x")
    assert (
        "is a file"
        in CliRunner().invoke(export_command, ["--to", "power", str(file_target)]).output
    )


def test_export_power_refuses_secret(in_workspace: Path, tmp_path: Path) -> None:
    _write(
        in_workspace,
        ".kiro/settings/mcp.json",
        json.dumps({"mcpServers": {"a": {"env": {"API_KEY": "abc"}}}}),
    )
    result = CliRunner().invoke(export_command, ["--to", "power", str(tmp_path / "p")])
    assert result.exit_code != 0
    assert "literal secret" in result.output


def test_export_power_name_without_remote(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    plain = tmp_path / "My Repo"
    plain.mkdir()
    monkeypatch.chdir(plain)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    result = CliRunner().invoke(export_command, ["--to", "power", str(tmp_path / "p"), "--dry-run"])
    assert "power my-repo 0.1.0" in result.output


def test_export_agents_md_cli(in_workspace: Path, tmp_path: Path) -> None:
    out = tmp_path / "AGENTS.md"
    empty = CliRunner().invoke(export_command, ["--to", "agents-md", str(out)])
    assert "no always included steering" in empty.output
    _kiro(in_workspace)
    dry = CliRunner().invoke(export_command, ["--to", "agents-md", str(out), "--dry-run"])
    assert "from 2 steering file(s)" in dry.output
    assert not out.exists()
    assert CliRunner().invoke(export_command, ["--to", "agents-md", str(out)]).exit_code == 0
    assert out.read_text().startswith("# AGENTS.md")
    refused = CliRunner().invoke(export_command, ["--to", "agents-md", str(out)])
    assert "use --force" in refused.output
    forced = CliRunner().invoke(export_command, ["--to", "agents-md", str(out), "--force"])
    assert forced.exit_code == 0


def test_power_name_falls_back_when_the_remote_fails(
    in_workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise ConfigError("no remote")

    monkeypatch.setattr("steersync.sync.resolve_project", broken)
    result = CliRunner().invoke(export_command, ["--to", "power", str(tmp_path / "p"), "--dry-run"])
    assert "power project 0.1.0" in result.output
