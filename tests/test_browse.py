import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import browse, paths, sync
from steersync.cli_browse import search_command, show_command, why_command
from steersync.config import Config
from steersync.errors import GitError
from tests.conftest import PROJECT_SLUG, SKILL_DOC, CentralCommit, central_global, central_project


@pytest.fixture
def seeded(central_commit: CentralCommit) -> str:
    def mutate(work: Path) -> None:
        skill = central_global(work, "skills") / "release"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(SKILL_DOC)
        other = work / "projects" / "acme" / "web" / "steering"
        other.mkdir(parents=True)
        (other / "web.md").write_text("# Web\n\nUse RUFF for python too.\n")
        (central_project(work) / "logo.md").write_bytes(b"\x00\x01binary")
        (central_project(work) / "notes.txt").write_text("not synced\n")

    return central_commit(mutate, "add skill and web")


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, seeded: str
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def _snapshot(config: Config, env: dict[str, str]) -> sync.CentralSnapshot:
    url = sync.central_url(config)
    with sync.central_lock(config, env, url):
        return sync.refresh_central(config, env, url)


def test_central_files_and_slugs(config: Config, env: dict[str, str], seeded: str) -> None:
    snapshot = _snapshot(config, env)
    selected = config.enabled_collections()
    assert browse.project_slugs(snapshot.cache_dir, config, selected) == [
        "acme/platform/api",
        "acme/web",
    ]
    every = {
        loc.central_path for loc, _ in browse.central_files(snapshot.cache_dir, config, selected)
    }
    assert {
        "global/steering/rules.md",
        "global/skills/release/SKILL.md",
        f"projects/{PROJECT_SLUG}/steering/python.md",
        "projects/acme/web/steering/web.md",
    } <= every
    assert f"projects/{PROJECT_SLUG}/steering/notes.txt" not in every
    only_global = browse.central_files(snapshot.cache_dir, config, selected, scope="global")
    assert {loc.scope for loc, _ in only_global} == {"global"}
    web = browse.central_files(snapshot.cache_dir, config, selected, scope="acme/web")
    assert [loc.central_path for loc, _ in web] == ["projects/acme/web/steering/web.md"]


def test_locate(config: Config) -> None:
    selected = config.enabled_collections()
    assert browse.locate("global/steering/a.md", config, selected) == browse.Location(
        "global/steering/a.md", "steering", None
    )
    found = browse.locate("projects/acme/x/skills/s/SKILL.md", config, selected)
    assert found is not None
    assert (found.collection, found.scope) == ("skills", "acme/x")
    assert browse.locate("global/steering/a.txt", config, selected) is None
    assert browse.locate("projects/acme/x/other/a.md", config, selected) is None
    assert browse.locate("README.md", config, selected) is None


def test_receivers(config: Config) -> None:
    steering = config.collections["steering"]
    specs = config.collections["specs"]
    assert "every machine" in browse.receivers(browse.Location("g", "steering", None), steering)
    assert browse.receivers(browse.Location("g", "specs", None), specs) == "every project"
    assert browse.receivers(browse.Location("p", "specs", "acme/x"), specs) == "the project acme/x"


def test_last_commit_handles_git_failure(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise GitError("boom")

    monkeypatch.setattr("steersync.gitops.run_git", broken)
    assert browse.last_commit(config, tmp_path, "x", {}) is None


def test_search_cli(in_project: Path) -> None:
    result = CliRunner().invoke(search_command, ["ruff"])
    assert result.exit_code == 0, result.output
    assert (
        f"projects/{PROJECT_SLUG}/steering/python.md:7  [steering, {PROJECT_SLUG}]  Use ruff."
        in result.output
    )
    assert "projects/acme/web/steering/web.md:3  [steering, acme/web]" in result.output
    assert "2 match(es)" in result.output
    scoped = CliRunner().invoke(search_command, ["RUFF", "--project", "acme/web", "--json"])
    document = json.loads(scoped.output)
    assert [m["path"] for m in document["matches"]] == ["projects/acme/web/steering/web.md"]
    assert document["matches"][0]["line"] == 3
    glob = CliRunner().invoke(search_command, ["venafi", "--global", "-c", "skills", "--json"])
    assert {m["scope"] for m in json.loads(glob.output)["matches"]} == {"global"}
    both = CliRunner().invoke(search_command, ["x", "--global", "--project", "a"])
    assert both.exit_code == 2
    unknown = CliRunner().invoke(search_command, ["x", "-c", "nope"])
    assert unknown.exit_code != 0


def test_search_offline_note(in_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = sync.refresh_central

    def offline(*args: object, **kwargs: object) -> sync.CentralSnapshot:
        return real(*args, **kwargs)._replace(offline=True)  # type: ignore[arg-type]

    monkeypatch.setattr("steersync.sync.refresh_central", offline)
    result = CliRunner().invoke(search_command, ["ruff"])
    assert "using the cached copy" in result.output


def test_search_long_lines_and_binary(tmp_path: Path) -> None:
    text = tmp_path / "a.md"
    text.write_text("x" * 300 + " needle\n")
    binary = tmp_path / "b.md"
    binary.write_bytes(b"\xff\xfe needle")
    location = browse.Location("a.md", "steering", None)
    matches = browse.search([(location, text), (location, binary)], "NEEDLE")
    assert len(matches) == 1
    assert matches[0].text.endswith("...")
    assert len(matches[0].text) == browse.MAX_LINE_CHARS


def test_show_cli(in_project: Path, seeded: str) -> None:
    result = CliRunner().invoke(show_command, [f"projects/{PROJECT_SLUG}/steering/python.md"])
    assert result.exit_code == 0, result.output
    assert "collection: steering" in result.output
    assert f"scope: {PROJECT_SLUG}" in result.output
    assert " seed\n" in result.output  # the commit that last changed it, not the tip
    assert seeded[:7] not in result.output
    assert f"received by: the project {PROJECT_SLUG}" in result.output
    assert result.output.endswith("Use ruff.\n")
    as_json = json.loads(
        CliRunner().invoke(show_command, ["global/skills/release/SKILL.md", "--json"]).output
    )
    assert as_json["scope"] == "global"
    assert as_json["last_commit"]["subject"] == "add skill and web"
    assert "every machine" in as_json["received_by"]
    binary = CliRunner().invoke(show_command, [f"projects/{PROJECT_SLUG}/steering/logo.md"])
    assert "(binary file, 8 bytes)" in binary.output
    missing = CliRunner().invoke(show_command, ["global/steering/none.md"])
    assert "is not a synced file" in missing.output
    escape = CliRunner().invoke(show_command, ["../../etc/passwd"])
    assert escape.exit_code != 0


def test_show_without_trailing_newline(in_project: Path, central_commit: CentralCommit) -> None:
    def mutate(work: Path) -> None:
        (central_global(work) / "bare.md").write_text("# Bare")

    central_commit(mutate)
    result = CliRunner().invoke(show_command, ["global/steering/bare.md"])
    assert result.output.endswith("# Bare\n")


def test_why_cli(in_project: Path, config: Config, env: dict[str, str]) -> None:
    sync.pull(config, workspace_root=in_project, env=env)
    steering = in_project / ".kiro" / "steering"
    result = CliRunner().invoke(why_command, [str(steering / "python.md")])
    assert result.exit_code == 0, result.output
    assert f"central path: projects/{PROJECT_SLUG}/steering/python.md" in result.output
    assert "pulled at: " in result.output
    assert "state: unchanged since the last pull" in result.output
    (steering / "python.md").write_text("# Mine\n")
    edited = json.loads(
        CliRunner().invoke(why_command, [str(steering / "python.md"), "--json"]).output
    )
    assert edited["state"] == "edited"
    assert edited["collection"] == "steering"
    assert edited["scope"] == PROJECT_SLUG
    (steering / "local.md").write_text("# Local\n")
    local = json.loads(
        CliRunner().invoke(why_command, ["--json", ".kiro/steering/local.md"]).output
    )
    assert local["state"] == "local-only"
    assert local["commit"] is None
    readme = CliRunner().invoke(why_command, ["README.md"])
    assert "not part of any enabled collection" in readme.output
    global_file = paths.kiro_home(env) / "steering" / "rules.md"
    in_global = json.loads(CliRunner().invoke(why_command, [str(global_file), "--json"]).output)
    assert in_global["scope"] == "global"
    assert in_global["central_path"] == "global/steering/rules.md"
    assert in_global["state"] == "unchanged"


def test_why_not_pulled(in_project: Path, config: Config, env: dict[str, str]) -> None:
    _snapshot(config, env)
    steering = in_project / ".kiro" / "steering"
    steering.mkdir(parents=True)
    (steering / "python.md").write_text("# Python\n")
    result = json.loads(
        CliRunner().invoke(why_command, [str(steering / "python.md"), "--json"]).output
    )
    assert result["state"] == "not-pulled"


def test_why_needs_origin_and_repository(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "x.md").write_text("x")
    monkeypatch.chdir(loose)
    assert "inside a git repository" in CliRunner().invoke(why_command, ["x.md"]).output
    from tests.conftest import git

    git("init", "-q", str(loose), cwd=tmp_path, env=env)
    assert "no origin remote" in CliRunner().invoke(why_command, ["x.md"]).output


def test_history_cut_at(tmp_path: Path) -> None:
    commit = browse.Commit("abc1234", "2026-12-01", "s", "abc1234full")
    assert not browse.history_cut_at(tmp_path, commit)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "shallow").write_text("abc1234full\n")
    assert browse.history_cut_at(tmp_path, commit)
    assert not browse.history_cut_at(tmp_path, commit._replace(full_sha="other"))


def test_show_notes_short_history(in_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("steersync.browse.history_cut_at", lambda *_: True)
    result = CliRunner().invoke(show_command, ["global/steering/rules.md"])
    assert "the change may be older" in result.output


def test_show_and_search_fail_cleanly_without_remote(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty.yaml"
    empty.write_text(f"paths:\n  cache_dir: {tmp_path / 'cache'}\n")
    monkeypatch.setenv("STEERSYNC_CONFIG", str(empty))
    monkeypatch.chdir(project)
    assert CliRunner().invoke(show_command, ["global/steering/rules.md"]).exit_code != 0
    assert CliRunner().invoke(search_command, ["x"]).exit_code != 0
    (project / ".kiro" / "steering").mkdir(parents=True)
    (project / ".kiro" / "steering" / "a.md").write_text("# A\n")
    result = json.loads(CliRunner().invoke(why_command, [".kiro/steering/a.md", "--json"]).output)
    assert result["state"] == "local-only"
