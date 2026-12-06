"""steersync new: every template passes the real linter with no warning or error."""

import json
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from steersync import cli_new
from steersync.config import Config
from steersync.errors import UnsafePathError
from steersync.interaction import Interaction
from steersync.lint import LintReport, lint_paths
from steersync.scaffold import (
    COLLECTION,
    KINDS,
    ScaffoldError,
    ScaffoldOptions,
    default_description,
    scaffold,
    title,
    validate_name,
)


@click.group()
@click.option("--config", "config_path", default=None)
def group(config_path: str | None) -> None:
    """A throwaway group holding only the command under test."""


group.add_command(cli_new.new)


def lint_files(config: Config, kind: str, paths: list[Path], root: Path | None) -> LintReport:
    profile = config.collections[COLLECTION[kind]].lint
    return lint_paths(paths, config.lint, root, profile=profile)


def loud(report: LintReport) -> list[str]:
    """Findings at warning or above."""
    return [f.render() for f in report.findings if f.severity in {"warning", "error"}]


CASES: list[tuple[str, ScaffoldOptions]] = [
    ("steering", ScaffoldOptions()),
    ("steering", ScaffoldOptions("always")),
    ("steering", ScaffoldOptions("fileMatch", ("src/**/*.py", "tests/**/*.py"))),
    ("steering", ScaffoldOptions("auto")),
    ("steering", ScaffoldOptions("auto", description="Database rules. Use when editing SQL.")),
    ("skill", ScaffoldOptions()),
    ("agent", ScaffoldOptions()),
    ("hook", ScaffoldOptions()),
    ("hook", ScaffoldOptions(trigger="PostToolUse")),
    ("prompt", ScaffoldOptions()),
]


@pytest.mark.parametrize(("kind", "options"), CASES)
def test_every_template_passes_lint(
    kind: str, options: ScaffoldOptions, config: Config, tmp_path: Path
) -> None:
    directory = tmp_path / "out" / COLLECTION[kind]
    written: list[Path] = []
    for item in scaffold(kind, "api-conventions", options):
        path = directory / item.relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.content)
        written.append(path)
    assert loud(lint_files(config, kind, written, tmp_path / "out")) == []
    # The collection as a directory too (skills and agents are linted per collection).
    assert (
        loud(
            lint_paths(
                [directory], config.lint, None, profile=config.collections[COLLECTION[kind]].lint
            )
        )
        == []
    )


def test_steering_front_matter() -> None:
    manual = scaffold("steering", "api-conventions")[0]
    assert manual.relative == "api-conventions.md"
    assert manual.content.startswith(b"---\ninclusion: manual\n---\n\n# Api conventions\n")
    file_match = scaffold("steering", "py", ScaffoldOptions("fileMatch", ("a/*.py", " ")))[0]
    assert b'fileMatchPattern: ["a/*.py"]\n' in file_match.content
    auto_file = scaffold("steering", "db", ScaffoldOptions("auto"))[0].content.decode()
    assert "name: db\n" in auto_file
    assert 'description: "Rules for db. Use when working on db."' in auto_file


def test_skill_has_trigger_evals() -> None:
    skill, evals = scaffold("skill", "release-notes")
    assert skill.relative == "release-notes/SKILL.md"
    assert evals.relative == "release-notes/evals/triggers.json"
    data = json.loads(evals.content)
    assert set(data) == {"should_trigger", "should_not_trigger"}
    assert data["should_trigger"]
    assert data["should_not_trigger"]
    assert b"name: release-notes\n" in skill.content


def test_descriptions_and_titles() -> None:
    assert title("api-rest-conventions") == "Api rest conventions"
    assert "Use when" in default_description("skill", "x")
    assert "Use when" in default_description("agent", "x")
    custom = scaffold(
        "agent", "reviewer", ScaffoldOptions(description="Reviews code. Use when asked.")
    )
    assert b'description: "Reviews code. Use when asked."' in custom[0].content


@pytest.mark.parametrize(
    "name", ["Api", "a/b", "../x", "-x", "x-", "a--b", "a_b", "", "x" * 65, ".hidden"]
)
def test_invalid_names(name: str) -> None:
    with pytest.raises(ScaffoldError, match="invalid name"):
        validate_name(name)


def test_name_is_also_a_safe_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("steersync.scaffold._NAME_RE", __import__("re").compile(".*"))
    with pytest.raises(UnsafePathError):
        validate_name("..")


def test_option_errors() -> None:
    with pytest.raises(ScaffoldError, match="--pattern"):
        scaffold("steering", "x", ScaffoldOptions("fileMatch"))
    with pytest.raises(ScaffoldError, match="inclusion must be"):
        scaffold("steering", "x", ScaffoldOptions("Always"))
    with pytest.raises(ScaffoldError, match="unknown kind"):
        scaffold("power", "x")
    assert set(KINDS) == set(COLLECTION)


# --- the click command ------------------------------------------------------------------


@pytest.fixture
def in_project(project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def invoke(*args: str) -> Any:
    return CliRunner().invoke(group, ["new", *args])


def test_new_steering_defaults_to_manual(in_project: Path, config: Config) -> None:
    result = invoke("steering", "api-conventions")
    assert result.exit_code == 0, result.output
    path = in_project / ".kiro" / "steering" / "api-conventions.md"
    assert "wrote .kiro/steering/api-conventions.md" in result.output
    assert "Next: edit it, then steersync lint" in result.output
    assert path.read_text().startswith("---\ninclusion: manual\n")
    assert loud(lint_files(config, "steering", [path], in_project)) == []


def test_new_refuses_to_overwrite(in_project: Path) -> None:
    assert invoke("prompt", "review").exit_code == 0
    path = in_project / ".kiro" / "prompts" / "review.md"
    path.write_text("# Mine\n")
    again = invoke("prompt", "review")
    assert again.exit_code == 2
    assert "already exists; use --force" in again.output
    assert path.read_text() == "# Mine\n"
    forced = invoke("prompt", "review", "--force")
    assert forced.exit_code == 0
    assert path.read_text().startswith("# Review\n")


@pytest.mark.parametrize("kind", ["skill", "agent", "hook", "prompt"])
def test_new_each_kind_lints_clean(kind: str, in_project: Path, config: Config) -> None:
    result = invoke(kind, "release-notes", "--description", "Writes notes. Use when releasing.")
    assert result.exit_code == 0, result.output
    written = [
        in_project / line.removeprefix("wrote ")
        for line in result.output.splitlines()
        if line.startswith("wrote ")
    ]
    assert written
    assert all(p.is_file() for p in written)
    assert loud(lint_files(config, kind, written, in_project)) == []


def test_new_file_match_flags(in_project: Path, config: Config) -> None:
    result = invoke(
        "steering",
        "python",
        "--inclusion",
        "fileMatch",
        "--pattern",
        "**/*.py",
        "--pattern",
        "pyproject.toml",
    )
    assert result.exit_code == 0, result.output
    path = in_project / ".kiro" / "steering" / "python.md"
    assert 'fileMatchPattern: ["**/*.py", "pyproject.toml"]' in path.read_text()
    assert loud(lint_files(config, "steering", [path], in_project)) == []


def test_new_file_match_without_pattern_fails(in_project: Path) -> None:
    result = invoke("steering", "python", "--inclusion", "fileMatch")
    assert result.exit_code == 2
    assert not (in_project / ".kiro" / "steering" / "python.md").exists()


def test_new_invalid_name(in_project: Path) -> None:
    assert invoke("steering", "Bad_Name").exit_code == 2


def test_new_global(in_project: Path, env: dict[str, str], config: Config) -> None:
    result = invoke("skill", "release-notes", "--global")
    assert result.exit_code == 0, result.output
    skill = Path(env["HOME"]) / ".kiro" / "skills" / "release-notes" / "SKILL.md"
    assert skill.is_file()
    assert (skill.parent / "evals" / "triggers.json").is_file()
    assert loud(lint_files(config, "skill", [skill], None)) == []


def test_new_outside_git_needs_global(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    outside = tmp_path / "plain"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    result = invoke("steering", "rules")
    assert result.exit_code == 2
    assert invoke("steering", "rules", "--global").exit_code == 0
    assert (Path(env["HOME"]) / ".kiro" / "steering" / "rules.md").is_file()


def test_new_disabled_collection(
    in_project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = config_file.with_name("custom.yaml")
    custom.write_text(
        config_file.read_text() + "collections:\n  prompts:\n    enabled: false\n"
        "  steering:\n    global_path: null\n  hooks:\n    workspace_path: null\n"
    )
    monkeypatch.setenv("STEERSYNC_CONFIG", str(custom))
    assert invoke("prompt", "x").exit_code == 2
    assert invoke("steering", "x", "--global").exit_code == 2
    assert invoke("hook", "x").exit_code == 2


def _interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_new,
        "resolve_interaction",
        lambda **_: Interaction(True, False, False, False, "text"),
    )


def test_new_asks_on_a_terminal(
    in_project: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interactive(monkeypatch)
    answers = iter(["src/**/*.ts, web/**/*.ts"])
    monkeypatch.setattr(cli_new, "_ask_select", lambda message, choices, default: "fileMatch")
    monkeypatch.setattr(cli_new, "_ask_text", lambda message, default: next(answers))
    assert invoke("steering", "typescript").exit_code == 0
    text = (in_project / ".kiro" / "steering" / "typescript.md").read_text()
    assert 'fileMatchPattern: ["src/**/*.ts", "web/**/*.ts"]' in text

    monkeypatch.setattr(cli_new, "_ask_select", lambda message, choices, default: "auto")
    monkeypatch.setattr(cli_new, "_ask_text", lambda message, default: default)
    assert invoke("steering", "db-migrations").exit_code == 0
    path = in_project / ".kiro" / "steering" / "db-migrations.md"
    assert "Use when working on db migrations." in path.read_text()
    assert loud(lint_files(config, "steering", [path], in_project)) == []


@pytest.mark.parametrize(
    ("select", "text", "args"),
    [
        (None, "x", ()),
        ("fileMatch", None, ()),
        ("auto", None, ()),
    ],
)
def test_new_cancelled(
    select: str | None,
    text: str | None,
    args: tuple[str, ...],
    in_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _interactive(monkeypatch)
    monkeypatch.setattr(cli_new, "_ask_select", lambda message, choices, default: select)
    monkeypatch.setattr(cli_new, "_ask_text", lambda message, default: text)
    result = invoke("steering", "cancelled", *args)
    assert result.exit_code == 1
    assert not (in_project / ".kiro" / "steering" / "cancelled.md").exists()


def test_questionary_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    import questionary

    class Answer:
        def __init__(self, value: str) -> None:
            self.value = value

        def ask(self) -> str:
            return self.value

    seen: dict[str, Any] = {}

    def select(message: str, choices: list[Any], default: str) -> Answer:
        seen["choices"] = [c.value for c in choices]
        seen["default"] = default
        return Answer("auto")

    monkeypatch.setattr(questionary, "select", select)
    monkeypatch.setattr(questionary, "text", lambda message, default: Answer(default + "!"))
    assert cli_new._ask_select("?", [("a", "A"), ("b", "B")], "b") == "auto"
    assert seen == {"choices": ["a", "b"], "default": "b"}
    assert cli_new._ask_text("?", "x") == "x!"
