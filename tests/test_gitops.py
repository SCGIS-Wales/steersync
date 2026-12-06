import base64
import getpass
import threading
import time
from pathlib import Path

import pytest

from steersync import gitops
from steersync.config import Config, load_config
from steersync.errors import GitError
from steersync.logging_utils import redact
from tests.conftest import PROJECT_REMOTE, PROJECT_SLUG, CentralCommit, git, posix_only


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("ssh://git@gitlab.example.com:2222/acme/platform/api.git", "acme/platform/api"),
        ("https://gitlab.example.com/acme/platform/api.git", "acme/platform/api"),
        ("https://user:token@gitlab.example.com/acme/api", "acme/api"),
        ("git@github.com:SCGIS-Wales/steersync.git", "SCGIS-Wales/steersync"),
        ("file:///srv/git/steering.git", "steering"),
        ("/srv/git/steering.git/", "steering"),
    ],
)
def test_project_path_from_url(url: str, expected: str) -> None:
    assert gitops.project_path_from_url(url) == expected


def test_project_path_rejects_empty() -> None:
    with pytest.raises(GitError):
        gitops.project_path_from_url("https://gitlab.example.com/")


def test_project_slug_sanitises() -> None:
    assert gitops.project_slug(PROJECT_REMOTE) == PROJECT_SLUG
    assert gitops.project_slug("git@h:Acme Corp/My Repo.lock.git") == "acme-corp/my-repo"
    assert gitops.project_slug("git@h:../../etc/passwd") == "etc/passwd"
    with pytest.raises(GitError):
        gitops.project_slug("git@h:.../...")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("steering/acme/user-abc", "steering/acme/user-abc"),
        ("a//b", "a/b"),
        ("a/.hidden/b.lock", "a/hidden/b"),
        ("bad name~^:?*[\\", "bad-name"),
        ("x@{y}", "x-y"),
        ("a..b", "a.b"),
    ],
)
def test_sanitise_ref(raw: str, expected: str) -> None:
    assert gitops.sanitise_ref(raw) == expected


def test_build_branch_name_is_valid_ref(config: Config, env: dict[str, str]) -> None:
    name = gitops.build_branch_name(
        config, project="acme/platform/api", user="dejan", content_hash="0123456789abcdef"
    )
    assert name == "kiro-config/acme/platform/api/dejan-01234567"
    assert gitops.check_ref_format(config, name, env=env)
    assert not gitops.check_ref_format(config, "bad..name", env=env)


def test_build_branch_name_rejects_empty(env: dict[str, str], tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("branch:\n  template: '{project}{hash}'\n")
    config = load_config(env=env, explicit=path)
    with pytest.raises(GitError):
        gitops.build_branch_name(config, project="", user="u", content_hash="........")


def test_render_push_options(config: Config) -> None:
    options = gitops.render_push_options(
        config,
        project="acme/api",
        user="jdoe",
        content_hash="abcdef0123",
        title="Kiro config: acme/api (2 files, jdoe)",
    )
    assert options[0] == "merge_request.create"
    assert "merge_request.target=main" in options
    assert "merge_request.title=Kiro config: acme/api (2 files, jdoe)" in options


def test_parse_pre_push_stdin() -> None:
    zero = "0" * 40
    text = f"refs/heads/main abc123 refs/heads/main def456\n(delete) {zero} refs/heads/old 1234\nbroken line\n"
    refs = gitops.parse_pre_push_stdin(text)
    assert len(refs) == 2
    assert not refs[0].is_delete
    assert refs[1].is_delete


def test_redact_url() -> None:
    assert (
        gitops.redact_url("https://user:glpat-secret@gitlab.example.com/a.git")
        == "https://***@gitlab.example.com/a.git"
    )
    assert gitops.redact_url("git@host:a/b.git") == "git@host:a/b.git"


def test_git_environment_hardening(tmp_path: Path) -> None:
    env = gitops.git_environment(
        {"GIT_DIR": "/x", "SSH_AUTH_SOCK": "/s", "HTTPS_PROXY": "p"}, hooks_dir=tmp_path
    )
    assert "GIT_DIR" not in env
    assert env["SSH_AUTH_SOCK"] == "/s"
    assert env["HTTPS_PROXY"] == "p"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["STEERSYNC_ACTIVE"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert env["GIT_CONFIG_VALUE_0"] == str(tmp_path)
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"]


def test_run_git_missing_binary(env: dict[str, str], tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("git:\n  binary: definitely-not-git-xyz\n")
    config = load_config(env=env, explicit=path)
    with pytest.raises(GitError, match="not found"):
        gitops.git_version(config, env=env)


def test_run_git_failure_raises(config: Config, env: dict[str, str], tmp_path: Path) -> None:
    with pytest.raises(GitError, match="failed"):
        gitops.run_git(config, ["rev-parse", "HEAD"], cwd=tmp_path, env=env)
    assert gitops.repo_toplevel(config, tmp_path, env=env) is None


def test_run_git_timeout(
    config: Config, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    def boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(gitops, "_execute", boom)
    with pytest.raises(GitError, match="timed out"):
        gitops.run_git(config, ["status"], cwd=tmp_path, env=env)


def test_repo_helpers(
    config: Config, env: dict[str, str], project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        gitops.repo_toplevel(
            config, project / "sub" if (project / "sub").exists() else project, env=env
        )
        == project
    )
    assert gitops.remote_url(config, project, env=env) == PROJECT_REMOTE
    assert gitops.remote_url(config, project, "nope", env=env) is None
    assert gitops.git_dir(config, project, env=env) == project / ".git"
    assert gitops.hooks_dir(config, project, env=env) == project / ".git" / "hooks"
    # The operating system user comes first, then the git email, then the git name.
    assert gitops.current_user_id(config, project, env) == "tester"
    no_user = {k: v for k, v in env.items() if k not in {"USER", "LOGNAME", "USERNAME"}}
    assert gitops.current_user_id(config, project, no_user) == gitops.current_user_id(
        config, project, {**no_user, "USER": getpass.getuser()}
    )

    def no_login() -> str:
        raise KeyError("no passwd entry")

    monkeypatch.setattr(getpass, "getuser", no_login)
    assert gitops.current_user_id(config, project, no_user) == "test-user"
    assert (
        gitops.current_user_id(config, None, {**env, "GIT_CONFIG_GLOBAL": "/dev/null"}) == "tester"
    )
    assert gitops.git_version(config, env=env).startswith("git version")


def test_hooks_dir_honours_core_hookspath(
    config: Config, env: dict[str, str], project: Path
) -> None:
    git("config", "core.hooksPath", ".githooks", cwd=project, env=env)
    assert gitops.hooks_dir(config, project, env=env) == project / ".githooks"


def test_write_info_exclude_is_idempotent(
    config: Config, env: dict[str, str], project: Path
) -> None:
    assert gitops.write_info_exclude(config, project, "/.kiro/steering/", env=env) is True
    assert gitops.write_info_exclude(config, project, "/.kiro/steering/", env=env) is False
    content = (project / ".git" / "info" / "exclude").read_text()
    assert content.count("/.kiro/steering/") == 1


def test_cache_clone_and_refresh(
    config: Config,
    env: dict[str, str],
    central: Path,
    tmp_path: Path,
    central_commit: CentralCommit,
) -> None:
    cache = tmp_path / "cache" / "repo"
    git_env = gitops.git_environment(env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    first = gitops.head_commit(config, cache, env=git_env)
    (cache / "junk.txt").write_text("dirty")
    new = central_commit(
        lambda w: (w / "global" / "steering" / "extra.md").write_text("# Extra\n"), "extra"
    )
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    assert gitops.head_commit(config, cache, env=git_env) == new != first
    assert not (cache / "junk.txt").exists()
    assert (cache / "global" / "steering" / "extra.md").exists()


def test_cache_clone_updates_remote_url(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache" / "repo"
    git_env = gitops.git_environment(env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    git("remote", "set-url", "origin", "/nonexistent", cwd=cache, env=env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    assert gitops.remote_url(config, cache, env=git_env) == str(central)


def test_remote_branch_exists(config: Config, env: dict[str, str], central: Path) -> None:
    git_env = gitops.git_environment(env)
    assert gitops.remote_branch_exists(config, str(central), "main", env=git_env)
    assert not gitops.remote_branch_exists(config, str(central), "nope", env=git_env)
    assert gitops.remote_head_oid(config, str(central), "main", env=git_env)
    assert gitops.remote_head_oid(config, str(central), "nope", env=git_env) is None
    with pytest.raises(GitError):
        gitops.remote_branch_exists(
            config, str(central.parent / "missing.git"), "main", env=git_env
        )


def test_commit_and_push_branch(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache" / "repo"
    git_env = gitops.git_environment(env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    gitops.create_branch(config, cache, "feature/x", "origin/main", env=git_env)
    assert (
        gitops.commit_paths(
            config,
            cache,
            paths=["global"],
            message="noop",
            author_name="a",
            author_email="a@b",
            env=git_env,
        )
        is None
    )
    (cache / "global" / "new.md").write_text("# New\n")
    commit = gitops.commit_paths(
        config,
        cache,
        paths=["global"],
        message="add",
        author_name="a",
        author_email="a@b",
        env=git_env,
    )
    assert commit
    result, delivered = gitops.push_branch(
        config,
        cache,
        url=str(central),
        branch="feature/x",
        push_options=["merge_request.create"],
        env=git_env,
    )
    assert result.returncode == 0
    assert delivered is False
    assert gitops.remote_branch_exists(config, str(central), "feature/x", env=git_env)
    _, delivered = gitops.push_branch(
        config, cache, url=str(central), branch="feature/x", push_options=[], env=git_env
    )
    assert delivered is False
    with pytest.raises(GitError, match="push failed"):
        gitops.push_branch(
            config,
            cache,
            url=str(central.parent / "missing.git"),
            branch="feature/x",
            push_options=[],
            env=git_env,
        )


def test_push_options_accepted_when_advertised(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    git("config", "receive.advertisePushOptions", "true", cwd=central, env=env)
    cache = tmp_path / "cache" / "repo"
    git_env = gitops.git_environment(env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    gitops.create_branch(config, cache, "feature/y", "origin/main", env=git_env)
    (cache / "global" / "new.md").write_text("# New\n")
    gitops.commit_paths(
        config,
        cache,
        paths=["global"],
        message="add",
        author_name="a",
        author_email="a@b",
        env=git_env,
    )
    _, delivered = gitops.push_branch(
        config,
        cache,
        url=str(central),
        branch="feature/y",
        push_options=["merge_request.create"],
        env=git_env,
    )
    assert delivered is True


def test_empty_central_repository_explains_the_fix(
    config: Config, env: dict[str, str], tmp_path: Path
) -> None:
    """A new GitLab project without a README has no default branch yet."""
    from steersync.errors import GitError
    from tests.conftest import git

    empty = tmp_path / "empty.git"
    git("init", "-q", "--bare", str(empty), cwd=tmp_path, env=env)
    with pytest.raises(GitError, match="Initialize repository with a README"):
        gitops.ensure_cache_clone(
            config, url=str(empty), cache_dir=tmp_path / "cache-empty", env=env
        )


# --- HTTPS remotes: token authentication and failures that explain themselves -------------


def test_https_auth_env_is_scoped_and_encoded() -> None:
    found = gitops.https_auth_env("https://gitlab.example.com/team/repo.git", "glpat-abc")
    assert found["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert (
        found["GIT_CONFIG_VALUE_0"]
        == "Authorization: Basic " + base64.b64encode(b"oauth2:glpat-abc").decode()
    )
    assert gitops.https_auth_env("git@gitlab.example.com:team/repo.git", "glpat-abc") == {}
    assert gitops.https_auth_env("https://gitlab.example.com/team/repo.git", "") == {}


def test_https_auth_env_keeps_the_port_and_drops_user_info() -> None:
    found = gitops.https_auth_env(
        "https://jdoe@gitlab.example.com:8443/team/repo.git", "t", start=3
    )
    assert found == {
        "GIT_CONFIG_KEY_3": "http.https://gitlab.example.com:8443/.extraHeader",
        "GIT_CONFIG_VALUE_3": "Authorization: Basic " + base64.b64encode(b"oauth2:t").decode(),
    }


def test_git_environment_composes_config_pairs(tmp_path: Path) -> None:
    env = gitops.git_environment(
        {}, hooks_dir=tmp_path, extra_config=[("http.https://h/.extraHeader", "x: y")]
    )
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert {env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_KEY_1"]} == {
        "core.hooksPath",
        "http.https://h/.extraHeader",
    }


def test_git_environment_keeps_the_callers_config_pairs(tmp_path: Path) -> None:
    base = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
    env = gitops.git_environment(base, hooks_dir=tmp_path)
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "a.b"
    assert env["GIT_CONFIG_KEY_1"] == "core.hooksPath"
    assert gitops.git_environment({"GIT_CONFIG_COUNT": "x"})["GIT_CONFIG_COUNT"] == "x"


@pytest.mark.parametrize(
    ("stderr", "url", "fragment"),
    [
        ("remote: HTTP Basic: Access denied", "https://h/t/r.git", "git.https_token_auth"),
        (
            "fatal: could not read Username for 'https://h': terminal prompts disabled",
            "https://h/t/r.git",
            "credential helper",
        ),
        (
            "fatal: Authentication failed for 'https://h/t/r.git/'",
            "https://h/t/r.git",
            "$GITLAB_TOKEN",
        ),
        ("git@h: Permission denied (publickey).", "git@h:t/r.git", "https://h/t/r.git"),
        ("ssh: connect to host h port 22: Connection refused", "git@h:t/r.git", "port 22"),
        (
            "ssh: connect to host h port 22: Operation timed out",
            "ssh://git@h/t/r.git",
            "https://h/t/r.git",
        ),
        ("Connection to h port 22 timed out", "git@h:t/r.git", "steersync setup --remote"),
    ],
)
def test_auth_hint(stderr: str, url: str, fragment: str) -> None:
    assert fragment in (gitops.auth_hint(stderr, url) or "")


@pytest.mark.parametrize(
    ("stderr", "url"),
    [
        ("fatal: repository not found", "https://h/t/r.git"),
        ("remote: HTTP Basic: Access denied", "git@h:t/r.git"),
        ("git@h: Permission denied (publickey).", "https://h/t/r.git"),
        ("anything", "/srv/git/central.git"),
    ],
)
def test_auth_hint_is_silent_otherwise(stderr: str, url: str) -> None:
    assert gitops.auth_hint(stderr, url) is None


def test_auth_hint_when_the_token_itself_is_refused() -> None:
    hint = gitops.auth_hint(
        "remote: HTTP Basic: Access denied",
        "https://gitlab.example.com/t/r.git",
        token_env="ACME_TOKEN",
        token_auth=True,
    )
    assert hint is not None
    assert "$ACME_TOKEN" in hint
    assert "write_repository" in hint


def test_auth_failures_are_not_transient() -> None:
    assert not gitops.is_transient("remote: HTTP Basic: Access denied")
    assert not gitops.is_transient("git@h: Permission denied (publickey).")
    assert not gitops.is_transient("fatal: Authentication failed for 'https://h/t/r.git/'")


def test_token_header_is_redacted() -> None:
    assert "Zm9v" not in redact("Authorization: Basic Zm9v")
    assert "c2VjcmV0" not in redact("GIT_CONFIG_VALUE_1=Authorization: Basic c2VjcmV0")
    assert "abc123" not in redact("GIT_CONFIG_VALUE_0=abc123")
    assert "tok" not in redact("authorization: bearer tok")


def test_token_header_matches_only_the_central_host(
    env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git itself scopes the header to the central host: another host never receives it."""
    config_path = tmp_path / "c.yaml"
    config_path.write_text(
        "remote:\n  url: https://gitlab.example.com/acme/central.git\n"
        "git:\n  https_token_auth: true\n",
        encoding="utf-8",
    )
    config = load_config(env=env, explicit=config_path)
    git_env = {**gitops.git_environment(env), "GITLAB_TOKEN": "glpat-test-only"}

    def header_for(url: str) -> str:
        return gitops.run_git(
            config,
            ["config", "--get-urlmatch", "http.extraHeader", url],
            env=git_env,
            check=False,
        ).stdout.strip()

    expected = "Authorization: Basic " + base64.b64encode(b"oauth2:glpat-test-only").decode()
    assert header_for("https://gitlab.example.com/acme/other.git") == expected
    assert header_for("https://elsewhere.example.com/acme/other.git") == ""


def test_split_progress_handles_carriage_returns() -> None:
    lines, rest = gitops.split_progress(
        "Writing objects:  10% (1/10)\rWriting objects:  20% (2/10)\rWri"
    )
    assert lines == ["Writing objects:  10% (1/10)", "Writing objects:  20% (2/10)"]
    assert rest == "Wri"
    assert gitops.split_progress("a\r\nb\n\n") == (["a", "b"], "")
    assert gitops.split_progress("") == ([], "")


def _clone_with_commit(
    config: Config, central: Path, tmp_path: Path, git_env: dict[str, str]
) -> Path:
    clone = tmp_path / "cache" / "repo"
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=clone, env=git_env)
    gitops.create_branch(config, clone, "p", "origin/main", env=git_env)
    (clone / "global" / "new.md").write_text("# New\n", encoding="utf-8")
    gitops.commit_paths(
        config,
        clone,
        paths=["global"],
        message="new",
        author_name="a",
        author_email="a@b",
        env=git_env,
    )
    return clone


def test_push_reports_progress(
    config: Config, central: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    git_env = gitops.git_environment(env)
    clone = _clone_with_commit(config, central, tmp_path, git_env)
    seen: list[tuple[str, float]] = []
    threads: set[int] = set()

    def on_progress(stage: str, fraction: float) -> None:
        seen.append((stage, fraction))
        threads.add(threading.get_ident())

    result, _ = gitops.push_branch(
        config,
        clone,
        url=str(central),
        branch="p",
        push_options=[],
        env=git_env,
        on_progress=on_progress,
    )
    assert ("Writing objects", 1.0) in seen
    assert threads == {threading.get_ident()}  # reported on the calling thread
    assert "Writing objects" in result.stderr
    assert gitops.remote_branch_exists(config, str(central), "p", env=git_env)


def test_fetch_reports_progress(
    config: Config, central: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    git_env = gitops.git_environment(env)
    behind = tmp_path / "behind"
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=behind, env=git_env)
    clone = _clone_with_commit(config, central, tmp_path, git_env)
    git("push", "-q", str(central), "p:main", cwd=clone, env=env)
    seen: list[tuple[str, float]] = []
    gitops.ensure_cache_clone(
        config,
        url=str(central),
        cache_dir=behind,
        env=git_env,
        on_progress=lambda s, f: seen.append((s, f)),
    )
    assert seen
    assert all(0.0 <= fraction <= 1.0 for _, fraction in seen)
    assert (behind / "global" / "new.md").is_file()


def test_clone_with_progress_still_clones(
    config: Config, central: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    cache = tmp_path / "fresh"
    gitops.ensure_cache_clone(
        config,
        url=str(central),
        cache_dir=cache,
        env=gitops.git_environment(env),
        on_progress=lambda s, f: None,
    )
    assert (cache / "global" / "steering" / "rules.md").is_file()


def test_failure_text_survives_streaming(tmp_path: Path, env: dict[str, str]) -> None:
    with pytest.raises(GitError, match="ls-remote failed"):
        gitops.run_git(
            Config(),
            ["ls-remote", str(tmp_path / "missing")],
            env=gitops.git_environment(env),
            on_progress=lambda s, f: None,
        )


def test_a_failing_progress_callback_never_breaks_git(
    config: Config, central: Path, tmp_path: Path, env: dict[str, str]
) -> None:
    git_env = gitops.git_environment(env)
    clone = _clone_with_commit(config, central, tmp_path, git_env)

    def broken(stage: str, fraction: float) -> None:
        raise RuntimeError("display went away")

    result, _ = gitops.push_branch(
        config,
        clone,
        url=str(central),
        branch="p",
        push_options=[],
        env=git_env,
        on_progress=broken,
    )
    assert result.returncode == 0


def test_streaming_passes_stdin_and_reads_stdout(config: Config, env: dict[str, str]) -> None:
    seen: list[tuple[str, float]] = []
    result = gitops.run_git(
        config,
        ["hash-object", "--stdin"],
        env=gitops.git_environment(env),
        stdin="hello\n",
        on_progress=lambda s, f: seen.append((s, f)),
    )
    assert result.stdout.strip() == "ce013625030ba8dba906f756967f9e9ca394464a"
    assert seen == []


# --- ending running git -----------------------------------------------------------------


def _sleeping_git(tmp_path: Path, env: dict[str, str]) -> Config:
    """A configuration whose git binary is a shell script that waits a minute."""
    script = tmp_path / "slow-git"
    script.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
    script.chmod(0o755)
    path = tmp_path / "slow.yaml"
    path.write_text(f"git:\n  binary: {script}\n", encoding="utf-8")
    return load_config(env=env, explicit=path)


def _run_in_thread(
    config: Config, env: dict[str, str], stop: threading.Event | None = None
) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            if stop is None:
                gitops.run_git(config, ["status"], env=env)
            else:
                with gitops.stoppable(stop):
                    gitops.run_git(config, ["status"], env=env)
        except GitError as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


def _wait_for_running(count: int) -> None:
    deadline = time.monotonic() + 10
    while len(gitops._RUNNING) < count:
        assert time.monotonic() < deadline, "git never started"
        time.sleep(0.01)


@posix_only
def test_terminate_running_ends_the_process_group(tmp_path: Path, env: dict[str, str]) -> None:
    config = _sleeping_git(tmp_path, env)
    thread, errors = _run_in_thread(config, env)
    _wait_for_running(1)
    assert gitops.terminate_running() == 1
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert gitops._RUNNING == {}
    assert gitops.terminate_running() == 0


@posix_only
def test_a_stopped_call_ends_only_its_own_git(tmp_path: Path, env: dict[str, str]) -> None:
    config = _sleeping_git(tmp_path, env)
    stop = threading.Event()
    mine, my_errors = _run_in_thread(config, env, stop)
    other, other_errors = _run_in_thread(config, env)
    _wait_for_running(2)
    assert gitops.terminate_running(stop) == 1
    mine.join(5)
    assert not mine.is_alive()
    assert "was stopped" in str(my_errors[0])
    assert other.is_alive()
    assert gitops.terminate_running() == 1
    other.join(5)
    assert other_errors


def test_a_stopped_call_starts_no_git(config: Config, env: dict[str, str], tmp_path: Path) -> None:
    stop = threading.Event()
    stop.set()
    with gitops.stoppable(stop), pytest.raises(GitError, match="git status was stopped"):
        gitops.run_git(config, ["status"], cwd=tmp_path, env=env)
    # outside the stoppable block git runs again
    assert gitops.run_git(config, ["--version"], env=env).returncode == 0


def test_a_pool_thread_carries_the_stop(config: Config, env: dict[str, str]) -> None:
    from concurrent.futures import ThreadPoolExecutor

    stop = threading.Event()
    stop.set()

    def version() -> str:
        return gitops.git_version(config, env=env)

    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(version).result().startswith("git version")
        with gitops.stoppable(stop):
            carried = gitops.carrying_stop(version)
        with pytest.raises(GitError, match="was stopped"):
            pool.submit(carried).result()


def test_a_stopped_call_skips_the_backoff(
    config: Config, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    calls: list[int] = []
    stop = threading.Event()

    def flaky(*args: object, **kwargs: object) -> None:
        calls.append(1)
        stop.set()  # the call is cancelled while the first attempt runs
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(gitops, "_execute", flaky)
    started = time.monotonic()
    with gitops.stoppable(stop), pytest.raises(GitError, match="timed out"):
        gitops.run_git(config, ["fetch"], env=env, retries=3)
    assert calls == [1]
    assert time.monotonic() - started < 5
