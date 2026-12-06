import io
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import __version__, hooks, mcp_tools
from steersync.cli import main
from steersync.config import CONFIG_SCHEMA_URL, Config
from tests.conftest import PROJECT_SLUG, CentralCommit, central_project, git, with_branch_settings


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def test_version_and_help(runner: CliRunner) -> None:
    assert __version__ in runner.invoke(main, ["--version"]).output
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for command in (
        "pull",
        "push",
        "status",
        "lint",
        "install-hook",
        "init",
        "kiro-hook",
        "mcp-config",
        "mcp",
        "config",
        "doctor",
    ):
        assert command in result.output


def test_config_commands(runner: CliRunner, in_project: Path) -> None:
    show = runner.invoke(main, ["config", "show"])
    assert show.exit_code == 0
    assert json.loads(show.output)["remote"]["allow_local"] is True
    assert runner.invoke(main, ["config", "validate"]).output.startswith("ok:")
    default = runner.invoke(main, ["config", "default"])
    assert "forbidden_patterns" in default.output


def test_config_validate_failure(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_REMOTE", "http://insecure.example.com/x.git")
    result = runner.invoke(main, ["config", "validate"])
    assert result.exit_code == 2


def test_config_error_exit_code(runner: CliRunner, in_project: Path, tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("remote: [")
    result = runner.invoke(main, ["--config", str(bad), "doctor"])
    assert result.exit_code == 2


def test_doctor(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0
    assert f"project slug: {PROJECT_SLUG}" in result.output
    assert "origin: ssh://***@gitlab.example.com" in result.output
    assert "transport: local path, credential: not needed, proxy: none, reach: ok" in (
        result.output
    )


def test_doctor_names_an_unreachable_central(
    runner: CliRunner, in_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "missing.yaml"
    config.write_text(
        f"remote:\n  url: {tmp_path / 'missing.git'}\n  allow_local: true\n", encoding="utf-8"
    )
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config))
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0
    assert "transport: local path" in result.output
    assert "reach: failed (" in result.output


def test_doctor_outside_repo(
    runner: CliRunner, tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0
    assert "not inside a git repository" in result.output
    assert runner.invoke(main, ["lint"]).exit_code == 1
    assert runner.invoke(main, ["init"]).exit_code == 1
    assert runner.invoke(main, ["install-hook"]).exit_code == 1
    assert runner.invoke(main, ["kiro-hook", "--write"]).exit_code == 1
    push = runner.invoke(main, ["push"])
    assert push.exit_code == 1
    assert runner.invoke(main, ["push", "--from-hook"]).exit_code == 0


def test_init_and_install_hook(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["init", "--write-config", "--hook"])
    assert result.exit_code == 0, result.output
    assert (in_project / ".kiro" / "steersync.yaml").exists()
    assert (in_project / ".kiro" / "steering").is_dir()
    excluded = (in_project / ".git" / "info" / "exclude").read_text()
    assert "/.kiro/steering/" in excluded
    assert "/.kiro/skills/" in excluded
    assert "steersync.lock" not in excluded
    assert "collections: steering, specs" in result.output
    assert (in_project / ".git" / "hooks" / "pre-push").exists()
    second = runner.invoke(main, ["init", "--write-config"])
    assert second.exit_code == 0
    assert "Nothing to do" in second.output
    hook = runner.invoke(main, ["install-hook"])
    assert "unchanged" in hook.output
    (in_project / ".git" / "hooks" / "pre-push").write_text(
        "#!/bin/sh\n# managed by steersync old\n"
    )
    assert runner.invoke(main, ["install-hook"]).exit_code == 1
    assert "updated" in runner.invoke(main, ["install-hook", "--force"]).output


def test_pull_push_status_round_trip(
    runner: CliRunner, in_project: Path, central: Path, env: dict[str, str]
) -> None:
    pull = runner.invoke(main, ["pull"])
    assert pull.exit_code == 0, pull.output
    assert "+ python.md" in pull.output
    assert "applied 2 change(s)" in pull.output
    (in_project / ".kiro" / "steering" / "api.md").write_text(
        "---\ninclusion: manual\n---\n# API\n\nRules.\n"
    )
    status = runner.invoke(main, ["status"])
    assert status.exit_code == 0
    assert "+1 ~0 -0" in status.output
    assert status.output.rstrip().endswith("Next: steersync push")
    assert "+ api.md" not in status.output
    status_json = runner.invoke(main, ["status", "--json", "--no-lint"])
    assert json.loads(status_json.output)["workspace"]["steering"]["add"] == ["api.md"]
    push = runner.invoke(main, ["push"])
    assert push.exit_code == 0, push.output
    assert "pushed:" in push.output
    push_json = runner.invoke(main, ["push", "--json"])
    data = json.loads(push_json.output)
    assert data["status"] == "already-proposed"
    assert data["branch"].startswith("kiro-config/")
    assert runner.invoke(main, ["-q", "push", "--dry-run"]).exit_code == 0
    pull_json = runner.invoke(main, ["pull", "--json", "--no-global"])
    pulled = json.loads(pull_json.stdout)["scopes"]["workspace"]
    assert pulled["steering"]["plan"]["local_only"] == ["api.md"]
    assert set(pulled) == {
        "steering",
        "specs",
        "skills",
        "agents",
        "hooks",
        "settings",
        "sandbox",
        "workflows",
        "prompts",
        "agents-md",
        "kiroignore",
    }
    assert runner.invoke(main, ["--quiet", "pull", "--dry-run"]).exit_code == 0


def test_other_proposals_are_one_line(
    runner: CliRunner, in_project: Path, config_file: Path
) -> None:
    # Keep earlier proposals: by default a new push replaces them.
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(with_branch_settings(text, "  supersede_own: false\n"), encoding="utf-8")
    steering = in_project / ".kiro" / "steering"
    steering.mkdir(parents=True, exist_ok=True)
    for n in range(3):  # three pushes with different content leave two earlier proposals
        (steering / "note.md").write_text(f"# Note\n\nEdit {n}.\n", encoding="utf-8")
        result = runner.invoke(main, ["push"])
        assert result.exit_code == 0, result.output
    lines = [line for line in result.stderr.splitlines() if "proposal" in line]
    assert len(lines) == 1
    assert lines[0].startswith("note: 2 other open proposals for ")
    assert lines[0].endswith("(steersync status -v lists them)")
    assert "kiro-config/" not in result.stderr


def test_push_says_it_replaced_earlier_proposals_in_one_line(
    runner: CliRunner, in_project: Path
) -> None:
    steering = in_project / ".kiro" / "steering"
    steering.mkdir(parents=True, exist_ok=True)
    for n in range(2):
        (steering / "note.md").write_text(f"# Note\n\nEdit {n}.\n", encoding="utf-8")
        result = runner.invoke(main, ["push"])
        assert result.exit_code == 0, result.output
    lines = [line for line in result.output.splitlines() if "proposal" in line]
    assert len(lines) == 1
    assert (
        "; replaced 1 earlier proposal of yours (without GITLAB_TOKEN, steersync cannot close"
        in lines[0]
    )
    (steering / "note.md").write_text("# Note\n\nEdit 2.\n", encoding="utf-8")
    dry = runner.invoke(main, ["push", "--dry-run"])
    assert "would replace 1 earlier proposal of yours" in dry.output


def test_status_is_a_summary(fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(fleet_env["ahead"])
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0, result.output
    assert "+1 ~0 -0" in result.output
    assert "new.md" not in result.output
    assert "local only" not in result.output
    assert result.output.rstrip().endswith("Next: steersync push")
    assert len(result.output.splitlines()) <= 12


def test_status_verbose_lists_files(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["ahead"])
    assert "new.md" in CliRunner().invoke(main, ["status", "-v"]).output


def test_status_counts_proposals_and_lists_them_verbose(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["proposed"])
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0, result.output
    assert "1 open proposal " in result.output
    assert "kiro-config/" not in result.output
    assert result.output.rstrip().endswith("Next: get the merge request reviewed")
    assert "kiro-config/acme/proposed/" in CliRunner().invoke(main, ["status", "-v"]).output


def test_status_uses_the_config_option(
    runner: CliRunner, in_project: Path, config_file: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other.yaml"
    missing = tmp_path / "other-central.git"
    text = config_file.read_text(encoding="utf-8")
    other.write_text(
        text.replace(str(in_project.parent / "central.git"), str(missing)), encoding="utf-8"
    )
    assert str(missing) in other.read_text(encoding="utf-8")
    assert runner.invoke(main, ["status"]).exit_code == 0
    result = runner.invoke(main, ["--config", str(other), "status"])
    assert result.exit_code == 5, result.output
    assert "other-central.git" in result.output


def test_status_outside_a_repository_points_to_fleet(
    fleet_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0
    assert "steersync fleet" in result.output
    assert len(result.output.splitlines()) == 1


def test_status_global_outside_a_repository(
    fleet_env: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["status", "--global"])
    assert result.exit_code == 0, result.output
    assert "global   ~/.kiro" in result.output
    assert "Next: " in result.output


def test_pull_conflict_message(
    runner: CliRunner, in_project: Path, central: Path, central_commit: CentralCommit
) -> None:
    runner.invoke(main, ["pull"])
    (in_project / ".kiro" / "steering" / "python.md").write_text("# Mine\n")
    central_commit(lambda w: (central_project(w) / "python.md").write_text("# Theirs\n"))
    result = runner.invoke(main, ["pull"])
    assert result.exit_code == 0
    assert "locally modified" in result.output
    forced = runner.invoke(main, ["pull", "--force"])
    assert forced.exit_code == 0
    assert (in_project / ".kiro" / "steering" / "python.md").read_text() == "# Theirs\n"


def test_pull_failure_exit_code(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_REMOTE", str(in_project.parent / "missing.git"))
    result = runner.invoke(main, ["pull"])
    assert result.exit_code == 3
    assert runner.invoke(main, ["status", "--json"]).exit_code == 3
    status = runner.invoke(main, ["status"])
    assert status.exit_code == 5  # an error row, as in steersync fleet status
    assert status.output.rstrip().endswith("Next: steersync doctor")


def test_push_from_hook_never_blocks(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> None:
    (in_project / ".kiro" / "steering").mkdir(parents=True)
    (in_project / ".kiro" / "steering" / "bad.md").write_text("# Bad\n\nAKIAIOSFODNN7EXAMPLE\n")
    result = runner.invoke(
        main, ["push", "--from-hook"], input="refs/heads/main 1 refs/heads/main 2\n"
    )
    assert result.exit_code == 0
    assert "steering sync skipped" in result.output
    strict = runner.invoke(
        main, ["push", "--from-hook", "--strict"], input="refs/heads/main 1 refs/heads/main 2\n"
    )
    assert strict.exit_code == 4
    monkeypatch.setenv("STEERSYNC_STRICT", "1")
    assert runner.invoke(main, ["push", "--from-hook"], input="x 1 y 2\n").exit_code == 4
    monkeypatch.delenv("STEERSYNC_STRICT")
    deletes = runner.invoke(
        main, ["push", "--from-hook"], input=f"(delete) {'0' * 40} refs/heads/old 1\n"
    )
    assert deletes.exit_code == 0
    assert deletes.output == ""
    monkeypatch.setenv("STEERSYNC_ACTIVE", "1")
    assert runner.invoke(main, ["push", "--from-hook"]).output == ""


def test_push_from_hook_uses_pre_commit_remote(
    runner: CliRunner,
    in_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    central: Path,
    env: dict[str, str],
) -> None:
    (in_project / ".kiro" / "steering").mkdir(parents=True)
    (in_project / ".kiro" / "steering" / "ok.md").write_text("# OK\n\nfine\n")
    monkeypatch.setenv("PRE_COMMIT_REMOTE_URL", "https://gitlab.example.com/hooked/repo.git")
    result = runner.invoke(
        main, ["push", "--from-hook"], input="refs/heads/main 1 refs/heads/main 2\n"
    )
    assert result.exit_code == 0, result.output
    branches = git("branch", "--list", "kiro-config/hooked/repo/*", cwd=central, env=env)
    assert "kiro-config/hooked/repo/" in branches


def test_push_bad_config_from_hook(runner: CliRunner, in_project: Path, tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("remote: [")
    assert runner.invoke(main, ["--config", str(bad), "push", "--from-hook"]).exit_code == 0
    assert runner.invoke(main, ["--config", str(bad), "push"]).exit_code == 2


def test_lint_command(runner: CliRunner, in_project: Path) -> None:
    steering = in_project / ".kiro" / "steering"
    steering.mkdir(parents=True)
    (steering / "ok.md").write_text("# OK\n\nfine\n")
    assert runner.invoke(main, ["lint"]).exit_code == 0
    (steering / "bad.md").write_text("---\ninclusion: nope\n---\n# Bad\n")
    result = runner.invoke(main, ["lint"])
    assert result.exit_code == 4
    assert "[fm-inclusion]" in result.output
    as_json = runner.invoke(main, ["lint", "--json", str(steering / "bad.md")])
    assert json.loads(as_json.output)["errors"] == 1
    assert runner.invoke(main, ["-q", "lint"]).exit_code == 4


def test_kiro_hook_and_mcp_config(runner: CliRunner, in_project: Path) -> None:
    v3 = runner.invoke(main, ["kiro-hook"])
    assert json.loads(v3.output)["hooks"][0]["trigger"] == "SessionStart"
    assert runner.invoke(main, ["kiro-hook", "--engine", "v2"]).exit_code == 2  # V3 only
    written = runner.invoke(main, ["kiro-hook", "--write"])
    assert written.exit_code == 0
    assert (in_project / ".kiro" / "hooks" / "steersync.json").exists()
    mcp = runner.invoke(
        main, ["mcp-config", "--remote", "git@h:a/b.git", "--command", "/usr/local/bin/uvx"]
    )
    data = json.loads(mcp.output)["mcpServers"]["steersync"]
    assert data["command"] == "/usr/local/bin/uvx"
    assert data["env"]["STEERSYNC_REMOTE"] == "git@h:a/b.git"


def test_mcp_command_reports_missing_extra(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from steersync import mcp_server
    from steersync.errors import SteersyncError

    def boom() -> None:
        raise SteersyncError("needs extra")

    monkeypatch.setattr(mcp_server, "serve", boom)
    assert runner.invoke(main, ["mcp"]).exit_code == 1


def test_json_logging_option(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STEERSYNC_REMOTE", str(in_project.parent / "missing.git"))
    result = runner.invoke(main, ["--log-format", "json", "--log-level", "debug", "pull"])
    assert result.exit_code == 3
    assert '"level": "ERROR"' in result.output


def test_config_fixture_type(config: Config) -> None:
    assert config.remote.allow_local is True


def test_init_and_pull_leave_no_steersync_file_in_the_work_tree(
    runner: CliRunner, in_project: Path, env: dict[str, str]
) -> None:
    """Acceptance 1: steersync state lives under .git; the work tree only gains the synced
    Kiro files themselves (which init excludes from the project repository)."""
    from tests.conftest import git, lock_file

    assert runner.invoke(main, ["init", "--hook"]).exit_code == 0
    assert git("status", "--porcelain", "--ignored", cwd=in_project, env=env) == ""
    assert runner.invoke(main, ["pull", "--no-global"]).exit_code == 0
    listed = git("status", "--porcelain", "--ignored", cwd=in_project, env=env)
    assert "steersync" not in listed
    assert lock_file(in_project).is_file()


def test_session_hook_output_is_bounded(runner: CliRunner, in_project: Path) -> None:
    result = runner.invoke(main, ["pull", "--quiet", "--best-effort"])
    assert result.exit_code == 0
    assert len(result.output) <= 3000


@pytest.mark.parametrize("limit", [None, 400])
def test_long_session_hook_output_is_cut(
    runner: CliRunner,
    in_project: Path,
    config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    limit: int | None,
) -> None:
    if limit is not None:
        text = config_file.read_text(encoding="utf-8")
        config_file.write_text(f"{text}hook:\n  max_output_chars: {limit}\n", encoding="utf-8")
    # Many legacy agents make the once a day Kiro check print a long list of paths.
    monkeypatch.setenv("STEERSYNC_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("STEERSYNC_NO_KIRO_CHECK", raising=False)
    agents = in_project / ".kiro" / "agents"
    agents.mkdir(parents=True)
    for index in range(80):
        name = f"legacy-agent-with-a-rather-long-name-{index:03d}.json"
        (agents / name).write_text(json.dumps({"name": "a", "allowedTools": ["read"]}))
    result = runner.invoke(main, ["pull", "--quiet", "--best-effort"])
    assert result.exit_code == 0
    assert len(result.output) <= (limit or 3000)
    assert "below the version steersync supports" in result.stderr
    assert result.stderr.endswith("run steersync pull to see all of it\n")


def test_bound_keeps_errors_first() -> None:
    from steersync.hook_output import bound

    assert bound("out", "err", 100) == ("out", "err")
    out, err = bound("o" * 300, "e" * 300, 200)
    assert len(out) + len(err) <= 200
    assert out == ""
    assert err.startswith("e")
    assert err.endswith("run steersync pull to see all of it\n")
    out, err = bound("o" * 300, "e" * 10, 200)
    assert err.startswith("e" * 10)
    assert out.startswith("o")
    assert len(out) + len(err) <= 200


# --- doctor: the versions Kiro starts and the newest release ------------------------------


def _pin_mcp(env: dict[str, str], version: str) -> None:
    settings = Path(env["HOME"]) / ".kiro" / "settings"
    settings.mkdir(parents=True)
    entry = hooks.setup_mcp_entry()
    args = [a.replace(__version__, version) for a in entry["args"]]  # type: ignore[attr-defined]
    data = {"mcpServers": {"steersync": {**entry, "args": args}}}
    (settings / "mcp.json").write_text(json.dumps(data), encoding="utf-8")


def test_pin_mismatch_is_reported(runner: CliRunner, in_project: Path, env: dict[str, str]) -> None:
    del in_project
    _pin_mcp(env, "0.9.0")
    assert hooks.pinned_versions(env)["mcp"] == "0.9.0"
    report = mcp_tools.doctor(None)
    assert report.installed == __version__
    assert report.pins == {"hook": None, "mcp": "0.9.0"}
    assert "run steersync setup --yes" in (report.pin_problem or "")
    result = runner.invoke(main, ["doctor"])
    assert result.exit_code == 0
    assert f"steersync: {__version__}" in result.stdout
    assert "kiro starts: session hook (not pinned), mcp server 0.9.0" in result.stdout
    assert f"Kiro starts steersync 0.9.0 but {__version__} is installed" in result.stderr


def test_matching_pins_are_not_a_problem(
    runner: CliRunner, in_project: Path, env: dict[str, str]
) -> None:
    del in_project
    _pin_mcp(env, __version__)
    assert mcp_tools.doctor(None).pin_problem is None
    assert "Kiro starts steersync" not in runner.invoke(main, ["doctor"]).stderr


def test_check_update_is_opt_in(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del in_project
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("network used"))
    assert runner.invoke(main, ["doctor"]).exit_code in {0, 5}


class _Index:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> _Index:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, limit: int) -> bytes:
        return self.body[:limit]


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        ({"info": {"version": "99.0.0"}}, f"{__version__} installed, 99.0.0 available"),
        ({"info": {"version": __version__}}, f"{__version__} is the newest release"),
        ({"info": {}}, "update check failed"),
    ],
)
def test_check_update(
    runner: CliRunner,
    in_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, object],
    line: str,
) -> None:
    del in_project
    asked: list[tuple[str, float]] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> _Index:
        asked.append((request.full_url, timeout))
        return _Index(json.dumps(answer).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    result = runner.invoke(main, ["doctor", "--check-update"])
    assert result.exit_code == 0
    assert line in result.stdout
    assert asked == [("https://pypi.org/pypi/steersync/json", 3.0)]


def test_a_failed_update_check_is_one_note(
    runner: CliRunner, in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del in_project

    def offline(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr("urllib.request.urlopen", offline)
    result = runner.invoke(main, ["doctor", "--check-update"])
    assert result.exit_code == 0
    assert "update check failed: <urlopen error no route to host>" in result.stdout


# --- schema export --kind config and the schema header -------------------------------------


def test_schema_export_config_matches_the_committed_schema(tmp_path: Path) -> None:
    """Golden: regenerate with `steersync schema export --kind config --out schemas`."""
    result = CliRunner().invoke(
        main, ["schema", "export", "--kind", "config", "--out", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    generated = (tmp_path / "config.schema.json").read_text(encoding="utf-8")
    committed = Path(__file__).parent.parent / "schemas" / "config.schema.json"
    assert generated == committed.read_text(encoding="utf-8")
    schema = json.loads(generated)
    assert schema["$id"] == CONFIG_SCHEMA_URL
    assert "source_file" not in schema["properties"]
    assert {"remote", "gitlab", "collections"} <= set(schema["properties"])
    printed = CliRunner().invoke(main, ["schema", "export", "--kind", "config"])
    assert json.loads(printed.output) == schema


def test_default_config_validates_and_names_its_schema(runner: CliRunner) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    import yaml

    text = runner.invoke(main, ["config", "default"]).output
    assert text.splitlines()[0] == f"# yaml-language-server: $schema={CONFIG_SCHEMA_URL}"
    schema = json.loads(
        (Path(__file__).parent.parent / "schemas" / "config.schema.json").read_text("utf-8")
    )
    jsonschema.Draft202012Validator(schema).validate(yaml.safe_load(text))
    bad = {"remote": {"url": "x", "unknown": 1}}
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(bad))


# --- status with merge request states -------------------------------------------------------


class _MrOpener:
    def __init__(self, items: list[dict[str, object]]) -> None:
        self.items = items
        self.urls: list[str] = []

    def __call__(self, request: urllib.request.Request, timeout: float = 0) -> io.BytesIO:
        del timeout
        self.urls.append(request.full_url)
        return io.BytesIO(json.dumps(self.items).encode("utf-8"))


def _gitlab_env(monkeypatch: pytest.MonkeyPatch, items: list[dict[str, object]]) -> _MrOpener:
    opener = _MrOpener(items)
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test-token-000000000")
    monkeypatch.setenv("STEERSYNC_GITLAB_API_URL", "https://gitlab.example.com/api/v4")
    monkeypatch.setenv("STEERSYNC_GITLAB_PROJECT", "acme/kiro-config")
    return opener


def test_status_shows_merge_request_states(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["proposed"])
    branch = json.loads(CliRunner().invoke(main, ["status", "--json"]).output)["proposals"][0]
    merged_at = datetime.now(UTC) - timedelta(hours=2, minutes=5)
    opener = _gitlab_env(
        monkeypatch,
        [
            {"iid": 41, "source_branch": branch, "state": "opened", "web_url": "u/41"},
            {
                "iid": 40,
                "source_branch": "kiro-config/acme/proposed/tester-0123abcd",
                "state": "merged",
                "merged_at": merged_at.isoformat(),
            },
        ],
    )
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0, result.output
    assert "merge request !41 open" in result.output
    assert "merge request !40 merged 2 hours ago" in result.output
    assert result.output.rstrip().endswith("Next: get the merge request reviewed (!41)")
    assert sum("state=all" in url for url in opener.urls) == 1
    data = json.loads(CliRunner().invoke(main, ["status", "--json", "--no-lint"]).output)
    assert [(m["iid"], m["state"]) for m in data["merge_requests"]] == [
        (41, "opened"),
        (40, "merged"),
    ]
    assert data["merge_requests"][0]["source_branch"] == branch


def test_status_says_pull_once_merged(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["behind"])
    _gitlab_env(
        monkeypatch,
        [
            {
                "iid": 9,
                "source_branch": "kiro-config/acme/behind/tester-0123abcd",
                "state": "merged",
                "merged_at": datetime.now(UTC).isoformat(),
            }
        ],
    )
    result = CliRunner().invoke(main, ["status"])
    assert "merge request !9 merged just now" in result.output
    assert result.output.rstrip().endswith("Next: steersync pull")


def test_status_without_a_token_is_unchanged(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["proposed"])
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("no request without a token")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    result = CliRunner().invoke(main, ["status"])
    assert "merge request !" not in result.output
    data = json.loads(CliRunner().invoke(main, ["status", "--json", "--no-lint"]).output)
    assert data["merge_requests"] is None


def test_status_merge_request_failures_are_quiet(
    fleet_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(fleet_env["proposed"])
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-test-token-000000000")
    monkeypatch.delenv("STEERSYNC_GITLAB_API_URL", raising=False)  # local central: no API URL
    data = json.loads(CliRunner().invoke(main, ["status", "--json", "--no-lint"]).output)
    assert data["merge_requests"] == []
    _gitlab_env(monkeypatch, [])
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("unreachable")),
    )
    result = CliRunner().invoke(main, ["status"])
    assert result.exit_code == 0, result.output
    assert "merge request !" not in result.output
    assert result.output.rstrip().endswith("Next: get the merge request reviewed")
