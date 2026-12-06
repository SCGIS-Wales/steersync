"""Path and git edge case checks of ``steersync doctor``."""

import json
import subprocess
import unicodedata
from pathlib import Path

import pytest
from click.testing import CliRunner

from steersync import git_checks, sync
from steersync.cli import main
from steersync.config import Config
from steersync.errors import GitError
from steersync.git_checks import GitCheck
from steersync.paths import cache_repo_dir

from .conftest import git

NFC = unicodedata.normalize("NFC", "café.md")
NFD = unicodedata.normalize("NFD", "café.md")


# --- pure functions ---------------------------------------------------------------------------


def test_case_collisions_include_directories() -> None:
    paths = ["global/steering/Rules.md", "global/steering/rules.md", "Global/x.md", "a.md"]
    assert git_checks.case_collisions(paths) == [
        ("global/steering/Rules.md", "global/steering/rules.md"),
        ("global", "Global"),
    ]
    check = git_checks.case_check(paths)
    assert check.status == "warn"
    assert not check.ok
    assert "'global/steering/Rules.md' and 'global/steering/rules.md' (+1 more)" in check.detail
    assert check.hint


def test_case_check_ok() -> None:
    check = git_checks.case_check(["a.md", "b/a.md"])
    assert check == GitCheck("case collisions", "ok", "2 central paths, none differ by case")
    assert check.ok


def test_unicode_collision_warns() -> None:
    check = git_checks.unicode_check([NFC, NFD], platform="linux")
    assert check.status == "warn"
    assert "same name in NFC" in check.detail
    assert "precomposeunicode" not in check.detail


def test_unicode_precompose_false_on_macos() -> None:
    check = git_checks.unicode_check([NFD], platform="darwin", precompose="false")
    assert check.status == "warn"
    assert "core.precomposeunicode is false" in check.detail
    assert check.hint == "git config --global core.precomposeunicode true"
    collision = git_checks.unicode_check([NFC, NFD], platform="darwin", precompose="false")
    assert "core.precomposeunicode is false" in collision.detail


@pytest.mark.parametrize(
    ("platform", "precompose"),
    [("darwin", "true"), ("darwin", None), ("linux", "false"), ("darwin", "maybe")],
)
def test_unicode_ok(platform: str, precompose: str | None) -> None:
    check = git_checks.unicode_check([NFD, "a.md"], platform=platform, precompose=precompose)
    assert check.status == "ok"
    assert "1 NFD path(s)" in check.detail


def test_long_paths_skipped_off_windows() -> None:
    check = git_checks.long_path_check(["a" * 300], [Path("base")], platform="linux")
    assert check.status == "skipped"
    assert check.detail == "skipped: not Windows"
    assert check.ok


def test_long_paths_on_windows() -> None:
    base = Path("C:/Users/jdoe/work/api")
    long = "projects/acme/" + "x" * 250 + ".md"
    warn = git_checks.long_path_check([long, "a.md"], [base], platform="win32")
    assert warn.status == "warn"
    assert "core.longpaths is not set" in warn.detail
    assert warn.hint == "git config --global core.longpaths true"
    enabled = git_checks.long_path_check([long], [base], platform="win32", longpaths="true")
    assert enabled.status == "ok"
    assert "core.longpaths is true" in enabled.detail
    short = git_checks.long_path_check(["a.md"], [base], platform="win32", longpaths="false")
    assert short.status == "ok"
    empty = git_checks.long_path_check([], [base], platform="win32")
    assert "no central paths" in empty.detail


def test_hooks_path_check() -> None:
    assert git_checks.hooks_path_check(None).status == "ok"
    check = git_checks.hooks_path_check(".husky")
    assert check.status == "warn"
    assert "core.hooksPath is .husky" in check.detail
    assert "steersync push --from-hook" in check.hint


def test_environment_check() -> None:
    assert git_checks.environment_check({}).status == "ok"
    check = git_checks.environment_check({"GIT_DIR": ".git", "GIT_WORK_TREE": ""})
    assert check.status == "warn"
    assert check.detail.startswith("GIT_DIR=.git set;")


def test_layout_checks(tmp_path: Path) -> None:
    main_tree = git_checks.layout_checks(".git", ".git", "", tmp_path)
    assert [c.detail for c in main_tree] == ["main working tree", "not a submodule"]
    linked = git_checks.layout_checks(
        str(tmp_path / "main/.git/worktrees/x"), str(tmp_path / "main/.git"), "", tmp_path
    )
    assert "linked worktree" in linked[0].detail
    sub = git_checks.layout_checks(".git", ".git", str(tmp_path / "super") + "\n", tmp_path)
    assert sub[1].status == "warn"
    assert "submodule's own origin" in sub[1].detail


def test_lines_and_dict() -> None:
    checks = [git_checks.hooks_path_check("h"), git_checks.environment_check({})]
    out = git_checks.lines(checks)
    assert out[0].startswith("hooks path: warn, core.hooksPath is h;")
    assert out[1].startswith("  fix: add `steersync push --from-hook`")
    assert out[2] == "git environment: ok, GIT_DIR and GIT_WORK_TREE are not set"
    assert checks[0].to_dict()["ok"] is False


# --- against real repositories ----------------------------------------------------------------


def _cache(config: Config, env: dict[str, str], central: Path) -> Path:
    cache = cache_repo_dir(config, env, sync.central_url(config))
    cache.parent.mkdir(parents=True, exist_ok=True)
    git("clone", "-q", str(central), str(cache), cwd=cache.parent, env=env)
    return cache


def _commit_tree(cache: Path, env: dict[str, str], names: list[str]) -> None:
    """Point HEAD at a commit whose tree holds ``names``, without writing them to disk."""
    blob = git("hash-object", "-w", "--stdin", cwd=cache, env=env)
    entries = b"".join(f"100644 blob {blob}\t{n}".encode() + b"\0" for n in names)
    tree = (
        subprocess.run(
            ["git", "mktree", "-z"],
            cwd=cache,
            env=env,
            input=entries,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    commit = git("commit-tree", tree, "-m", "names", cwd=cache, env=env)
    git("update-ref", "HEAD", commit, cwd=cache, env=env)


def _by_name(checks: list[GitCheck]) -> dict[str, GitCheck]:
    return {c.check: c for c in checks}


def test_central_checks_read_the_cache_tree(
    config: Config, env: dict[str, str], central: Path, project: Path
) -> None:
    cache = _cache(config, env, central)
    _commit_tree(cache, env, ["README.md", "readme.md", NFC, NFD])
    checks = _by_name(git_checks.central_checks(config, project, env, platform="win32"))
    assert checks["case collisions"].status == "warn"
    assert "'README.md' and 'readme.md'" in checks["case collisions"].detail
    assert checks["unicode normalisation"].status == "warn"
    assert checks["windows long paths"].status == "ok"


def test_central_checks_skip_without_a_cache(config: Config, env: dict[str, str]) -> None:
    checks = git_checks.central_checks(config, None, env)
    assert len(checks) == 3
    assert all(c.detail == "skipped: no cache clone yet; run steersync pull" for c in checks)


def test_central_checks_skip_without_a_remote(config: Config, env: dict[str, str]) -> None:
    bare = config.model_copy(update={"remote": config.remote.model_copy(update={"url": ""})})
    checks = git_checks.central_checks(bare, None, env)
    assert {c.detail for c in checks} == {"skipped: no central repository configured"}


def test_central_checks_skip_when_git_fails(
    config: Config, env: dict[str, str], central: Path
) -> None:
    cache = _cache(config, env, central)
    git("update-ref", "-d", "HEAD", cwd=cache, env=env)
    checks = git_checks.central_checks(config, None, env)
    assert len(checks) == 3
    assert all(c.status == "skipped" and "ls-tree" in c.detail for c in checks)


def test_workspace_checks(config: Config, env: dict[str, str], project: Path) -> None:
    git("config", "core.hooksPath", ".husky", cwd=project, env=env)
    checks = _by_name(git_checks.workspace_checks(config, project, {**env, "GIT_DIR": "/x"}))
    assert checks["worktree"].detail == "main working tree"
    assert checks["submodule"].status == "ok"
    assert checks["hooks path"].status == "warn"


def test_workspace_checks_in_a_linked_worktree(
    config: Config, env: dict[str, str], project: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", str(linked), cwd=project, env=env)
    checks = _by_name(git_checks.workspace_checks(config, linked, env))
    assert "linked worktree" in checks["worktree"].detail
    assert checks["worktree"].status == "ok"


def test_workspace_checks_skip(config: Config, env: dict[str, str], tmp_path: Path) -> None:
    assert {c.detail for c in git_checks.workspace_checks(config, None, env)} == {
        "skipped: not inside a git repository"
    }
    plain = tmp_path / "plain"
    plain.mkdir()
    checks = git_checks.workspace_checks(
        config, plain, {**env, "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    )
    assert [c.status for c in checks] == ["skipped", "skipped", "ok"]
    assert checks[0].detail == checks[1].detail


def test_guarded_never_raises() -> None:
    def boom() -> list[GitCheck]:
        raise RuntimeError

    assert git_checks._guarded("x", boom) == [GitCheck("x", "skipped", "skipped: RuntimeError")]


def test_run_includes_every_check(config: Config, env: dict[str, str], project: Path) -> None:
    names = [c.check for c in git_checks.run(config, project, env)]
    assert names == [
        "case collisions",
        "unicode normalisation",
        "windows long paths",
        "worktree",
        "submodule",
        "hooks path",
        "git environment",
    ]


# --- doctor -----------------------------------------------------------------------------------


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def test_doctor_prints_the_git_checks(in_project: Path, env: dict[str, str]) -> None:
    git("config", "core.hooksPath", ".husky", cwd=in_project, env=env)
    result = CliRunner().invoke(main, ["doctor"])
    assert result.exit_code == 0
    assert "case collisions: skipped, skipped: no cache clone yet" in result.output
    assert "hooks path: warn, core.hooksPath is .husky" in result.output
    assert "  fix: add `steersync push --from-hook`" in result.output


def test_doctor_json(in_project: Path) -> None:
    result = CliRunner().invoke(main, ["doctor", "--json"])
    assert result.exit_code == 0
    checks = json.loads(result.output)["checks"]
    assert {c["check"] for c in checks} >= {"case collisions", "worktree", "git environment"}
    assert set(checks[0]) == {"check", "status", "ok", "detail", "hint"}


def test_git_error_text_is_redacted() -> None:
    def fail() -> list[GitCheck]:
        raise GitError("git ls-remote failed: https://jdoe:secret@gitlab.example.com/x")

    detail = git_checks._guarded("x", fail)[0].detail
    assert "secret" not in detail


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("plain.md", "plain.md"),
        ('"caf\\303\\251.md"', "café.md"),
        ('"a\\tb\\"c\\\\d"', 'a\tb"c\\d'),
        ('"x\\q"', "xq"),
        ('"end\\"', "end\\"),
        ('"', '"'),
    ],
)
def test_unquote_path(line: str, path: str) -> None:
    assert git_checks.unquote_path(line) == path
