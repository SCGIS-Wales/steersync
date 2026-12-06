"""Tests for reliability, resiliency and security hardening."""

import json
import logging
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from steersync import cli, gitops, mcp_tools, paths, retry, sync
from steersync.config import Config, load_config
from steersync.errors import (
    GitError,
    LimitExceededError,
    LockTimeoutError,
    SteersyncError,
    UnsafePathError,
)
from steersync.locking import exclusive_lock
from steersync.paths import global_steering_dir
from steersync.steering import snapshot_directory, write_lock
from tests.conftest import (
    CentralCommit,
    central_global,
    central_project,
    git,
    lock_file,
    posix_only,
)

PUSH_OPTIONS_REJECTED = (
    "fatal: the receiving end does not support push options\n"
    "fatal: the remote end hung up unexpectedly"
)

# Locking


def test_exclusive_lock_serialises_and_times_out(tmp_path: Path) -> None:
    lock = tmp_path / "locks" / "repo.lock"
    with (
        exclusive_lock(lock, timeout=1),
        pytest.raises(LockTimeoutError, match="timed out"),
        exclusive_lock(lock, timeout=0.3, poll_interval=0.05),
    ):
        pass  # pragma: no cover
    with exclusive_lock(lock, timeout=1):
        assert lock.exists()


def test_concurrent_pulls_share_cache_safely(
    config: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    errors: list[Exception] = []

    def worker() -> None:
        try:
            sync.pull(config, workspace_root=project, env=env)
        except Exception as exc:  # pragma: no cover - surfaced by the assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert (project / ".kiro" / "steering" / "python.md").exists()


def test_cache_lock_contention_raises(
    env: dict[str, str], project: Path, central: Path, tmp_path: Path
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        f"remote:\n  url: {central}\n  allow_local: true\n"
        f"paths:\n  cache_dir: {tmp_path / 'cache'}\nsync:\n  lock_timeout_seconds: 1\n"
    )
    config = load_config(env=env, explicit=path)
    cache_dir = paths.cache_repo_dir(config, env, str(central))
    with (
        exclusive_lock(cache_dir.with_name(cache_dir.name + ".lock"), timeout=1),
        pytest.raises(LockTimeoutError),
    ):
        sync.pull(config, workspace_root=project, env=env)


# Retries


class _FakeRun:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict[str, Any]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        code, err = outcome
        return subprocess.CompletedProcess(command, code, "", err)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr(time, "sleep", delays.append)
    return delays


def test_run_git_retries_transient_errors(
    config: Config, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    fake = _FakeRun(
        [
            (128, "fatal: unable to access: Could not resolve host: gitlab.example.com"),
            subprocess.TimeoutExpired(cmd="git", timeout=5),
            (0, ""),
        ]
    )
    monkeypatch.setattr(gitops, "_execute", fake)
    result = gitops.run_git(config, ["fetch"], retries=2)
    assert result.returncode == 0
    assert len(fake.calls) == 3
    assert len(no_sleep) == 2
    assert all(call["stdin"] is subprocess.DEVNULL for call in fake.calls)


def test_run_git_does_not_retry_permanent_errors(
    config: Config, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    fake = _FakeRun([(128, "fatal: Authentication failed for 'https://h/a.git'")])
    monkeypatch.setattr(gitops, "_execute", fake)
    with pytest.raises(GitError, match="Authentication failed"):
        gitops.run_git(config, ["fetch"], retries=3)
    assert len(fake.calls) == 1
    assert no_sleep == []


def test_run_git_gives_up_after_retries(
    config: Config, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    fake = _FakeRun([subprocess.TimeoutExpired(cmd="git", timeout=5)] * 3)
    monkeypatch.setattr(gitops, "_execute", fake)
    with pytest.raises(GitError, match="timed out"):
        gitops.run_git(config, ["push"], retries=2)
    assert len(fake.calls) == 3


def test_run_git_passes_input_when_given(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRun([(0, "")])
    monkeypatch.setattr(gitops, "_execute", fake)
    gitops.run_git(config, ["hash-object", "--stdin"], stdin="data")
    assert fake.calls[0]["input"] == "data"
    assert fake.calls[0]["stdin"] is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("fatal: unable to access 'x': Could not resolve host: h", True),
        ("error: RPC failed; HTTP 502 curl 22", True),
        ("fatal: the remote end hung up unexpectedly", True),
        ("ssh: connect to host h port 22: Connection refused", True),
        ("git fetch timed out after 120s", True),
        ("fatal: Authentication failed", False),
        ("fatal: repository 'x' not found", False),
        ("git@h: Permission denied (publickey).", False),
        (PUSH_OPTIONS_REJECTED, False),
    ],
)
def test_is_transient(message: str, expected: bool) -> None:
    assert gitops.is_transient(message) is expected


def test_backoff_delay_is_capped(env: dict[str, str], tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("git:\n  retry_backoff_seconds: 2\n  retry_max_backoff_seconds: 5\n")
    config = load_config(env=env, explicit=path)
    policy = gitops.git_retry_policy(config, retries=2)
    assert policy.attempts == 3
    assert 2 <= retry.backoff_delay(policy, 0) <= 2.5
    assert 5 <= retry.backoff_delay(policy, 10) <= 6.25


def test_run_git_reports_retries(
    config: Config, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    fake = _FakeRun(
        [
            (
                128,
                "fatal: unable to access 'https://h/a.git/': The requested URL returned error: 503",
            ),
            (0, ""),
        ]
    )
    monkeypatch.setattr(gitops, "_execute", fake)
    events: list[retry.RetryEvent] = []
    gitops.run_git(config, ["fetch"], retries=3, on_retry=events.append)
    assert [(e.operation, e.attempt, e.of) for e in events] == [("git fetch", 1, 4)]
    assert "returned error: 503" in events[0].reason


# Self healing cache


def test_corrupt_cache_is_recreated(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache" / "repo"
    git_env = gitops.git_environment(env)
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    (cache / ".git" / "HEAD").write_text("garbage\n")
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=git_env)
    assert (cache / "global" / "steering" / "rules.md").exists()
    assert gitops.head_commit(config, cache, env=git_env)


def test_half_written_cache_directory_is_replaced(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache" / "repo"
    cache.mkdir(parents=True)
    (cache / "leftover").write_text("partial clone")
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=env)
    assert not (cache / "leftover").exists()
    assert (cache / "global" / "steering" / "rules.md").exists()


def test_stale_index_lock_is_removed(
    config: Config, env: dict[str, str], central: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache" / "repo"
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=env)
    (cache / ".git" / "index.lock").write_text("")
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=env)
    assert not (cache / ".git" / "index.lock").exists()


def test_transient_refresh_failure_keeps_cache(
    config: Config,
    env: dict[str, str],
    central: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "cache" / "repo"
    gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=env)

    def offline(*args: object, **kwargs: object) -> None:
        raise GitError("git fetch failed (128): Could not resolve host: h")

    monkeypatch.setattr(gitops, "_refresh_clone", offline)
    with pytest.raises(GitError, match="resolve host"):
        gitops.ensure_cache_clone(config, url=str(central), cache_dir=cache, env=env)
    assert (cache / ".git").is_dir()


@posix_only
def test_cache_operations_do_not_run_git_hooks(
    config: Config, env: dict[str, str], project: Path, central: Path, tmp_path: Path
) -> None:
    sync.pull(config, workspace_root=project, env=env)
    cache = paths.cache_repo_dir(config, env, str(central))
    marker = tmp_path / "hook-ran"
    hook = cache / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    sync.pull(config, workspace_root=project, env=env)
    (project / ".kiro" / "steering" / "new.md").write_text("# New\n\nText.\n")
    assert sync.push(config, workspace_root=project, env=env).status == "pushed"
    assert not marker.exists()


def test_failed_push_leaves_cache_on_default_branch(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (project / ".kiro" / "steering").mkdir(parents=True)
    (project / ".kiro" / "steering" / "x.md").write_text("# X\n\nText.\n")

    def refuse(*args: object, **kwargs: object) -> None:
        raise GitError("git push failed (1): pre-receive hook declined")

    monkeypatch.setattr(gitops, "push_branch", refuse)
    with pytest.raises(GitError, match="declined"):
        sync.push(config, workspace_root=project, env=env)
    cache = paths.cache_repo_dir(config, env, str(central))
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=cache, env=env) == "main"
    assert git("status", "--porcelain", cwd=cache, env=env) == ""


# Content safety


@posix_only
def test_central_symlinks_are_never_followed(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    central_commit: CentralCommit,
    tmp_path: Path,
) -> None:
    secret = tmp_path / "home" / ".ssh" / "id_rsa"
    secret.parent.mkdir(parents=True)
    secret.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nsecret\n")

    def plant(work: Path) -> None:
        (central_global(work) / "evil.md").symlink_to(secret)
        (central_project(work) / "evil.md").symlink_to("../../../../../global/steering/rules.md")

    central_commit(plant, "plant symlinks")
    result = sync.pull(config, workspace_root=project, env=env)
    assert not (global_steering_dir(config, env) / "evil.md").exists()
    assert not (project / ".kiro" / "steering" / "evil.md").exists()
    assert all("evil.md" not in r.plan.add for r in result.results)


@posix_only
def test_central_directory_symlink_is_rejected(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    central_commit: CentralCommit,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.md").write_text("# Leak\n")

    def plant(work: Path) -> None:
        git("rm", "-rq", "global", cwd=work, env={**env})
        (work / "global").symlink_to(outside)

    central_commit(plant, "global becomes a symlink")
    with pytest.raises(UnsafePathError):
        sync.pull(config, workspace_root=None, env=env)


def test_limits_on_central_and_local_content(
    env: dict[str, str], project: Path, central: Path, tmp_path: Path
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        f"remote:\n  url: {central}\n  allow_local: true\n"
        f"paths:\n  cache_dir: {tmp_path / 'cache'}\nsync:\n  max_files: 1\n  max_total_bytes: 2048\n"
    )
    config = load_config(env=env, explicit=path)
    assert sync.pull(config, workspace_root=project, env=env).change_count == 2
    steering = project / ".kiro" / "steering"
    (steering / "a.md").write_text("# A\n")
    with pytest.raises(LimitExceededError, match="max_files"):
        sync.push(config, workspace_root=project, env=env)
    (steering / "a.md").unlink()
    (steering / "python.md").write_text("# Big\n\n" + "x" * 4096)
    with pytest.raises(LimitExceededError, match="max_total_bytes"):
        sync.push(config, workspace_root=project, env=env, run_lint=False)


@posix_only
def test_written_files_are_world_readable(
    config: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    sync.pull(config, workspace_root=project, env=env)
    mode = (project / ".kiro" / "steering" / "python.md").stat().st_mode & 0o777
    assert mode == 0o644


def test_lock_file_never_stores_credentials(tmp_path: Path) -> None:
    lock = tmp_path / "lock.json"
    write_lock(
        lock,
        remote="https://user:glpat-secret@gitlab.example.com/a.git",
        commit=None,
        collections={},
    )
    data = json.loads(lock.read_text())
    assert data["remote"] == "https://gitlab.example.com/a.git"
    assert "secret" not in lock.read_text()


def test_password_in_remote_url_is_warned(
    env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    config = load_config(env={**env, "STEERSYNC_REMOTE": "https://u:p@gitlab.example.com/a.git"})
    with caplog.at_level(logging.WARNING):
        assert sync._central_url(config).endswith("/a.git")
    assert "credential helper" in caplog.text


@posix_only
def test_snapshot_skips_symlinks_only_when_asked(tmp_path: Path) -> None:
    target = tmp_path / "real.md"
    target.write_text("# Real\n")
    steering = tmp_path / "steering"
    steering.mkdir()
    (steering / "link.md").symlink_to(target)
    assert "link.md" in snapshot_directory(steering)
    assert snapshot_directory(steering, follow_symlinks=False) == {}


def test_pull_lock_records_redacted_remote(
    config: Config, env: dict[str, str], project: Path, central: Path
) -> None:
    sync.pull(config, workspace_root=project, env=env)
    assert json.loads(lock_file(project).read_text())["remote"] == str(central)


# CLI safety


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def test_pull_best_effort(
    in_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = CliRunner()
    monkeypatch.setenv("STEERSYNC_REMOTE", str(tmp_path / "missing.git"))
    result = runner.invoke(cli.main, ["pull", "--best-effort"])
    assert result.exit_code == 0
    assert "steering pull skipped" in result.output
    assert runner.invoke(cli.main, ["pull"]).exit_code == 3
    bad = tmp_path / "bad.yaml"
    bad.write_text("remote: [")
    assert runner.invoke(cli.main, ["--config", str(bad), "pull", "--best-effort"]).exit_code == 0
    assert runner.invoke(cli.main, ["--config", str(bad), "pull"]).exit_code == 2


def test_hook_mode_survives_unexpected_errors(
    in_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    (in_project / ".kiro" / "steering").mkdir(parents=True)
    (in_project / ".kiro" / "steering" / "x.md").write_text("# X\n")

    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(sync, "push", explode)
    hooked = runner.invoke(cli.main, ["push", "--from-hook"], input="a 1 b 2\n")
    assert hooked.exit_code == 0
    assert "unexpected error" in hooked.output
    direct = runner.invoke(cli.main, ["push"])
    assert direct.exit_code == 1
    assert isinstance(direct.exception, RuntimeError)

    def disk_full(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sync, "push", disk_full)
    assert runner.invoke(cli.main, ["push", "--from-hook"], input="a 1 b 2\n").exit_code == 0
    failed = runner.invoke(cli.main, ["push"])
    assert failed.exit_code == 1
    assert "No space left" in failed.output


def test_hook_budget_bounds_git(config: Config) -> None:
    bounded = cli._hook_budget(config)
    assert bounded.git.timeout_seconds == min(
        config.git.timeout_seconds, config.hook.timeout_seconds
    )
    assert bounded.git.retries <= 1
    assert config.git.timeout_seconds == 120


@pytest.mark.parametrize(
    ("error", "code", "text"),
    [
        (KeyboardInterrupt(), 130, "interrupted"),
        (OSError("disk on fire"), 1, "disk on fire"),
        (RuntimeError("boom"), 1, "unexpected error: RuntimeError: boom"),
    ],
)
def test_run_entry_point_handles_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    code: int,
    text: str,
) -> None:
    def fail(**kwargs: object) -> None:
        raise error

    monkeypatch.setattr(cli, "main", fail)
    with pytest.raises(SystemExit) as exit_info:
        cli.run()
    assert exit_info.value.code == code
    assert text in capsys.readouterr().err


def test_run_entry_point_success(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli, "main", lambda **kwargs: calls.append(kwargs))
    cli.run()
    assert calls == [{"standalone_mode": True}]


def test_mcp_tools_report_configuration_errors(
    in_project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STEERSYNC_CONFIG", str(tmp_path / "missing.yaml"))
    for tool in (
        mcp_tools.pull,
        mcp_tools.push,
        mcp_tools.diff,
        mcp_tools.validate,
        mcp_tools.doctor,
        mcp_tools.list_collections,
    ):
        with pytest.raises(SteersyncError, match="missing"):
            tool()
    assert mcp_tools.kiro_check().cli_path is None


def test_read_only_cache_files_are_removed(tmp_path: Path) -> None:
    """Git writes objects read only; Windows refuses to delete those without help."""
    import stat as stat_module

    cache = tmp_path / "cache" / "repo"
    (cache / ".git" / "objects" / "ab").mkdir(parents=True)
    obj = cache / ".git" / "objects" / "ab" / "cdef"
    obj.write_bytes(b"x")
    obj.chmod(stat_module.S_IREAD)
    gitops.remove_tree(cache)
    assert not cache.exists()


@posix_only
def test_timeout_kills_the_whole_process_group(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git's ssh child must not outlive a timed out git (it held the connection open)."""
    import os
    import time as time_module

    pid_file = tmp_path / "child.pid"
    fake_git = tmp_path / "git"
    fake_git.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pid_file}\nwait\n")
    fake_git.chmod(0o755)
    slow = config.model_copy(
        update={"git": config.git.model_copy(update={"binary": str(fake_git)})}
    )
    with pytest.raises(GitError, match="timed out"):
        gitops.run_git(slow, ["fetch"], timeout=1)
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time_module.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the child of the timed out command is still running")


@posix_only
def test_timeout_kills_the_process_group_while_streaming(config: Config, tmp_path: Path) -> None:
    """With a progress listener the timeout still ends git and its children."""
    import os
    import time as time_module

    pid_file = tmp_path / "child.pid"
    fake_git = tmp_path / "git"
    fake_git.write_text(
        "#!/bin/sh\nprintf 'Writing objects:  50%% (1/2)\\r' >&2\n"
        f"sleep 60 &\necho $! > {pid_file}\nwait\n"
    )
    fake_git.chmod(0o755)
    slow = config.model_copy(
        update={"git": config.git.model_copy(update={"binary": str(fake_git)})}
    )
    seen: list[tuple[str, float]] = []
    with pytest.raises(GitError, match="timed out"):
        gitops.run_git(slow, ["push"], timeout=1, on_progress=lambda s, f: seen.append((s, f)))
    assert seen == [("Writing objects", 0.5)]
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time_module.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the child of the timed out command is still running")


@posix_only
def test_timeout_after_git_closed_its_error_output(config: Config, tmp_path: Path) -> None:
    fake_git = tmp_path / "git"
    fake_git.write_text("#!/bin/sh\nexec 2>&-\nsleep 30\n")
    fake_git.chmod(0o755)
    slow = config.model_copy(
        update={"git": config.git.model_copy(update={"binary": str(fake_git)})}
    )
    with pytest.raises(GitError, match="timed out"):
        gitops.run_git(slow, ["fetch"], timeout=1, on_progress=lambda s, f: None)


def test_default_ssh_command_fails_fast() -> None:
    env = gitops.git_environment({"PATH": "/usr/bin"})
    assert "ConnectTimeout=" in env["GIT_SSH_COMMAND"]
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"]
    assert gitops.git_environment({"GIT_SSH_COMMAND": "ssh -i key"})["GIT_SSH_COMMAND"] == (
        "ssh -i key"
    )


def test_cache_lock_is_released_when_the_holder_dies(tmp_path: Path) -> None:
    """The lock is an operating system lock (flock or msvcrt.locking): a killed holder
    cannot leave it behind, so the next process acquires it within the timeout."""
    import subprocess
    import sys
    import time as time_module

    lock = tmp_path / "cache.lock"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from steersync.locking import exclusive_lock\n"
        f"with exclusive_lock(Path({str(lock)!r}), timeout=5):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(60)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(LockTimeoutError), exclusive_lock(lock, timeout=0.5, poll_interval=0.05):
            pass
        holder.kill()  # SIGKILL on POSIX: no cleanup code runs in the holder
        holder.wait(timeout=10)
        started = time_module.monotonic()
        with exclusive_lock(lock, timeout=5, poll_interval=0.05):
            acquired_after = time_module.monotonic() - started
        assert acquired_after < 5
    finally:
        if holder.poll() is None:
            holder.kill()
        if holder.stdout is not None:
            holder.stdout.close()


@pytest.mark.parametrize(
    "stderr",
    [
        "Connection to 172.65.251.78 port 22 timed out",
        "ssh: connect to host gitlab.com port 22: No route to host",
        "ssh: connect to host gitlab.com port 22: Network is unreachable",
    ],
)
def test_ssh_connect_failures_are_transient(stderr: str) -> None:
    advice = (
        "\nfatal: Could not read from remote repository.\n\n"
        "Please make sure you have the correct access rights\nand the repository exists.\n"
    )
    assert gitops.is_transient(stderr + advice)
    assert gitops.failure_reason(stderr + advice) == stderr
    assert gitops.without_advice(stderr + advice) == stderr


def test_error_message_drops_git_advice(
    config: Config, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    stderr = (
        "ERROR: Repository not found.\nfatal: Could not read from remote repository.\n\n"
        "Please make sure you have the correct access rights\nand the repository exists.\n"
    )
    monkeypatch.setattr(gitops, "_execute", _FakeRun([(128, stderr)]))
    with pytest.raises(GitError) as raised:
        gitops.run_git(config, ["fetch"], retries=0)
    assert str(raised.value) == "git fetch failed (128): ERROR: Repository not found."


# --- token authentication over HTTPS: the token never leaves the environment --------------

TEST_TOKEN = "glpat-only-for-tests-0123456789"


def _token_config(tmp_path: Path, env: dict[str, str], url: str) -> Config:
    path = tmp_path / "token.yaml"
    path.write_text(
        f"remote:\n  url: {url}\ngit:\n  https_token_auth: true\n  retry_backoff_seconds: 0\n"
        "  retry_max_backoff_seconds: 0\n",
        encoding="utf-8",
    )
    return load_config(env=env, explicit=path)


def _secrets() -> tuple[str, ...]:
    import base64

    return (TEST_TOKEN, base64.b64encode(f"oauth2:{TEST_TOKEN}".encode()).decode())


def test_token_reaches_git_only_through_the_environment(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _token_config(tmp_path, env, "https://gitlab.example.com/acme/central.git")
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_execute(command: Any, *, env: Any, **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(command), dict(env)))
        return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    caplog.set_level(logging.DEBUG)
    git_env = {**gitops.git_environment(env, hooks_dir=tmp_path), "GITLAB_TOKEN": TEST_TOKEN}
    gitops.run_git(
        config,
        ["ls-remote", "--heads", "--", "https://gitlab.example.com/acme/central.git"],
        env=git_env,
    )
    ((command, child_env),) = seen
    assert child_env["GIT_CONFIG_COUNT"] == "2"
    assert child_env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert child_env["GIT_CONFIG_KEY_1"] == "http.https://gitlab.example.com/.extraHeader"
    assert child_env["GIT_CONFIG_VALUE_1"] == f"Authorization: Basic {_secrets()[1]}"
    assert child_env["GIT_TRACE_REDACT"] == "1"
    for secret in _secrets():
        assert not any(secret in arg for arg in command)
        assert secret not in caplog.text
    # The caller's mapping is not changed, so the header is never added twice.
    assert "GIT_CONFIG_VALUE_1" not in git_env


@pytest.mark.parametrize(
    ("enabled", "url", "token"),
    [
        (False, "https://gitlab.example.com/acme/central.git", TEST_TOKEN),
        (True, "git@gitlab.example.com:acme/central.git", TEST_TOKEN),
        (True, "https://gitlab.example.com/acme/central.git", ""),
    ],
)
def test_no_header_unless_opted_in_over_https_with_a_token(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    url: str,
    token: str,
) -> None:
    config = _token_config(tmp_path, env, url)
    config = config.model_copy(
        update={"git": config.git.model_copy(update={"https_token_auth": enabled})}
    )
    seen: list[dict[str, str]] = []

    def fake_execute(command: Any, *, env: Any, **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append(dict(env))
        return subprocess.CompletedProcess(list(command), 0, "", "")

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    gitops.run_git(config, ["--version"], env={**env, "GITLAB_TOKEN": token})
    assert not any(value.startswith("Authorization") for value in seen[0].values())


def test_refused_credentials_explain_themselves_and_are_not_retried(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _token_config(tmp_path, env, "https://gitlab.example.com/acme/central.git")
    calls: list[int] = []

    def fake_execute(command: Any, **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(1)
        stderr = (
            f"remote: HTTP Basic: Access denied\nAuthorization: Basic {_secrets()[1]}\n"
            "fatal: Authentication failed for 'https://gitlab.example.com/acme/central.git/'\n"
        )
        return subprocess.CompletedProcess(list(command), 128, "", stderr)

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(GitError) as raised:
        gitops.run_git(
            config, ["fetch", "origin"], env={**env, "GITLAB_TOKEN": TEST_TOKEN}, retries=2
        )
    assert len(calls) == 1
    text = str(raised.value)
    assert "$GITLAB_TOKEN was refused by gitlab.example.com" in text
    for secret in _secrets():
        assert secret not in text
        assert secret not in caplog.text


def test_push_and_ls_remote_failures_carry_the_hint(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "git@gitlab.example.com:acme/central.git"
    config = _token_config(tmp_path, env, url)

    def fake_execute(command: Any, **_: Any) -> subprocess.CompletedProcess[str]:
        stderr = "git@gitlab.example.com: Permission denied (publickey).\n"
        return subprocess.CompletedProcess(list(command), 128, "", stderr)

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    https = "https://gitlab.example.com/acme/central.git"
    with pytest.raises(GitError, match=https):
        gitops.push_branch(config, tmp_path, url=url, branch="b", push_options=(), env=env)
    with pytest.raises(GitError, match=https):
        gitops.remote_branch_exists(config, url, "b", env=env)


def test_a_failed_https_call_never_shows_the_token(
    tmp_path: Path, env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """A real git against a closed local port, with every trace switched on."""
    url = "https://127.0.0.1:9/acme/central.git"
    config = _token_config(tmp_path, env, url)
    caplog.set_level(logging.DEBUG)
    traced = {
        **gitops.git_environment(env),
        "GITLAB_TOKEN": TEST_TOKEN,
        "GIT_TRACE": "1",
        "GIT_TRACE_CURL": "1",
        "GIT_CURL_VERBOSE": "1",
        "GIT_TRACE_REDACT": "0",
    }
    with pytest.raises(GitError) as raised:
        gitops.run_git(config, ["ls-remote", "--heads", "--", url], env=traced, timeout=30)
    for secret in _secrets():
        assert secret not in str(raised.value)
        assert secret not in caplog.text


def test_doctor_never_shows_the_token(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://127.0.0.1:9/acme/central.git"
    config_path = tmp_path / "token.yaml"
    config_path.write_text(
        f"remote:\n  url: {url}\ngit:\n  https_token_auth: true\n  probe_timeout_seconds: 30\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_path))
    monkeypatch.setenv("GITLAB_TOKEN", TEST_TOKEN)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli.main, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "transport: https 127.0.0.1:9" in result.output
    assert "token from $GITLAB_TOKEN" in result.output
    report = mcp_tools.doctor(str(tmp_path)).model_dump_json()
    assert "token from $GITLAB_TOKEN" in report
    for secret in _secrets():
        assert secret not in result.output
        assert secret not in report
