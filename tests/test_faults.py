"""Fault injection: a flaky GitLab, a git server that drops connections, a full disk and a
read only file system. Nothing really sleeps; every fault is injected at the boundary the
code uses (an HTTP server on 127.0.0.1, git's process runner, the steering file writer)."""

import errno
import http.server
import json
import logging
import os
import subprocess
import tempfile
import threading
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import TracebackType
from typing import IO, Any, NamedTuple, Self

import pytest
from click.testing import CliRunner

from steersync import gitlab, gitops, sync
from steersync.cli import main
from steersync.config import Config, load_config
from steersync.errors import GitError, GitLabError
from steersync.retry import RetryBudget, RetryEvent, RetryPolicy
from tests.conftest import CentralCommit, central_project

CENTRAL = "ssh://git@gitlab.example.com/acme/kiro-config.git"
TOKEN = "glpat-test-token-do-not-leak"
MAINTENANCE = (
    "<!DOCTYPE html><html><head><title>GitLab is not responding (503)</title></head>"
    "<body><h1>503</h1><p>We are performing scheduled maintenance.</p></body></html>"
)


# --- a GitLab stub on 127.0.0.1 ------------------------------------------------------------


class Answer(NamedTuple):
    status: int
    body: str = "[]"
    headers: tuple[tuple[str, str], ...] = ()
    content_type: str = "application/json"


class StubGitLab:
    """Answers each request with the next scripted answer, then repeats the last one."""

    def __init__(self) -> None:
        self.answers: list[Answer] = []
        self.requests: list[dict[str, str]] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                stub.requests.append(
                    {"path": self.path, **{k.lower(): v for k, v in self.headers.items()}}
                )
                answer = stub.answers.pop(0) if len(stub.answers) > 1 else stub.answers[0]
                data = answer.body.encode("utf-8")
                self.send_response(answer.status)
                self.send_header("Content-Type", answer.content_type)
                self.send_header("Content-Length", str(len(data)))
                for key, value in answer.headers:
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = _answer  # noqa: N815 - http.server's naming
            do_POST = _answer  # noqa: N815
            do_PUT = _answer  # noqa: N815

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    @property
    def api_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host!s}:{port}/api/v4"

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def stub() -> Iterator[StubGitLab]:
    with StubGitLab() as server:
        yield server


class Clock:
    """An injected clock: sleeping only moves time forward."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def time(self) -> float:
        return self.now


def _direct_opener() -> Callable[..., Any]:
    """urlopen without proxies from the environment between the client and 127.0.0.1."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def client_for(
    config: Config,
    stub: StubGitLab,
    *,
    policy: RetryPolicy,
    budget: RetryBudget | None = None,
) -> tuple[gitlab.GitLabClient, Clock, list[RetryEvent]]:
    clock = Clock()
    events: list[RetryEvent] = []
    client = gitlab.resolve_client(
        config, {"GITLAB_TOKEN": TOKEN}, CENTRAL, on_retry=events.append, budget=budget
    )._replace(
        api_url=stub.api_url,
        opener=_direct_opener(),
        policy=policy,
        sleep=clock.sleep,
        clock=clock.time,
    )
    return client, clock, events


def test_gitlab_retries_rate_limits_and_outages_then_succeeds(
    config: Config, stub: StubGitLab, caplog: pytest.LogCaptureFixture
) -> None:
    stub.answers.extend(
        [
            Answer(429, '{"message": "429 Too Many Requests"}', (("Retry-After", "3"),)),
            Answer(429, '{"message": "429 Too Many Requests"}'),
            Answer(502, "<html><body>502 Bad Gateway</body></html>", (), "text/html"),
            Answer(503, MAINTENANCE, (), "text/html"),
            Answer(200, '[{"iid": 4, "source_branch": "b", "web_url": "u"}]'),
        ]
    )
    policy = RetryPolicy(attempts=6, base_delay=1.0, max_delay=45.0, jitter=0.25)
    client, clock, events = client_for(config, stub, policy=policy)
    with caplog.at_level(logging.DEBUG):
        found = gitlab.open_merge_requests(client)
    assert [mr.iid for mr in found] == [4]
    assert len(stub.requests) == 5
    assert all(request["private-token"] == TOKEN for request in stub.requests)
    assert [event.reason for event in events] == [
        "GitLab 429",
        "GitLab 429",
        "GitLab 502",
        "GitLab 503",
    ]
    # Retry-After wins; a 429 without one waits GitLab's minute, capped by max_delay;
    # 502 and 503 back off exponentially (base * 2**n plus up to 25 % jitter).
    assert clock.slept[:2] == [3.0, 45.0]
    assert 4.0 <= clock.slept[2] <= 5.0
    assert 8.0 <= clock.slept[3] <= 10.0
    assert clock.now == pytest.approx(sum(clock.slept))
    assert TOKEN not in caplog.text


def test_gitlab_default_rate_limit_wait_is_a_minute_under_a_higher_cap(
    config: Config, stub: StubGitLab
) -> None:
    stub.answers.extend([Answer(429), Answer(200)])
    client, clock, _ = client_for(
        config, stub, policy=RetryPolicy(attempts=3, base_delay=1.0, max_delay=300.0)
    )
    gitlab.open_merge_requests(client)
    assert clock.slept == [gitlab.RATE_LIMIT_DEFAULT_DELAY]


def test_gitlab_run_budget_stops_retries_with_a_readable_message(
    config: Config, stub: StubGitLab, caplog: pytest.LogCaptureFixture
) -> None:
    stub.answers.append(Answer(503, MAINTENANCE, (), "text/html"))
    budget = RetryBudget(2)
    client, clock, events = client_for(
        config, stub, policy=RetryPolicy(attempts=10, base_delay=1.0, max_delay=5.0), budget=budget
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(GitLabError) as caught:
        gitlab.open_merge_requests(client)
    message = str(caught.value)
    assert len(stub.requests) == 3  # the first attempt and the two retries the budget had
    assert len(events) == len(clock.slept) == 2
    assert budget.remaining == 0
    assert message.startswith("GitLab API GET merge_requests failed with HTTP 503 after 3")
    assert message.endswith("retry budget for this run used up")
    assert TOKEN not in message
    assert "<html" not in message.lower()
    assert "Traceback" not in message
    assert TOKEN not in caplog.text
    # The budget is per run: the next call on the same client fails without retrying.
    stub.requests.clear()
    with pytest.raises(GitLabError, match="retry budget"):
        gitlab.open_merge_requests(client)
    assert len(stub.requests) == 1


def test_gitlab_attempts_run_out_with_a_readable_message(config: Config, stub: StubGitLab) -> None:
    stub.answers.append(Answer(502, "<html><body>502 Bad Gateway</body></html>", (), "text/html"))
    client, _, events = client_for(
        config, stub, policy=RetryPolicy(attempts=3, base_delay=0.5, max_delay=1.0)
    )
    with pytest.raises(GitLabError) as caught:
        gitlab.open_merge_requests(client)
    message = str(caught.value)
    assert "HTTP 502 after 3 attempts" in message
    assert len(events) == 2
    assert TOKEN not in message
    assert "<html" not in message.lower()


def test_gitlab_auth_refusal_is_not_retried_and_does_not_leak_the_token(
    config: Config, stub: StubGitLab
) -> None:
    stub.answers.append(Answer(401, '{"message": "401 Unauthorized"}'))
    client, clock, events = client_for(
        config, stub, policy=RetryPolicy(attempts=5, base_delay=1.0, max_delay=1.0)
    )
    with pytest.raises(GitLabError) as caught:
        gitlab.open_merge_requests(client)
    assert len(stub.requests) == 1
    assert events == []
    assert clock.slept == []
    assert "GITLAB_TOKEN" in str(caught.value)
    assert TOKEN not in str(caught.value)


# --- a git server that drops the connection ------------------------------------------------

HUNG_UP = "fatal: the remote end hung up unexpectedly\nfatal: early EOF\n"


def doc(name: str, version: int) -> str:
    return f"---\ninclusion: always\n---\n# {name}\n\nVersion {version}.\n"


NAMES = ("a.md", "b.md", "c.md", "d.md")


def publish(version: int) -> Callable[[Path], None]:
    def mutate(work: Path) -> None:
        directory = central_project(work)
        directory.mkdir(parents=True, exist_ok=True)
        for name in NAMES:
            (directory / name).write_text(doc(name, version), encoding="utf-8")

    return mutate


class DroppingServer:
    """Make the next ``failures`` git network calls named ``verbs`` fail as if the server hung up."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, failures: int, verbs: Sequence[str]):
        self.failures = failures
        self.calls: list[str] = []
        real = gitops._execute
        wanted = set(verbs)

        def execute(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            verb = next((arg for arg in command[1:] if arg in wanted), None)
            if verb is not None:
                self.calls.append(verb)
                if self.failures > 0:
                    self.failures -= 1
                    return subprocess.CompletedProcess(list(command), 128, "", HUNG_UP)
            return real(command, **kwargs)

        monkeypatch.setattr(gitops, "_execute", execute)


def test_pull_retries_a_dropped_connection_then_succeeds(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    central_commit: CentralCommit,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    central_commit(publish(1))
    sync.pull(config, workspace_root=project, env=env, include_global=False)
    head = central_commit(publish(2))
    server = DroppingServer(monkeypatch, failures=2, verbs=("fetch",))
    with caplog.at_level(logging.WARNING):
        result = sync.pull(config, workspace_root=project, env=env, include_global=False)
    assert server.calls == ["fetch", "fetch", "fetch"]
    assert not result.offline
    assert result.commit == head
    assert caplog.text.count("failed transiently") == 2
    for name in NAMES:
        assert (project / ".kiro" / "steering" / name).read_text() == doc(name, 2)


def test_pull_falls_back_to_the_cache_when_the_server_keeps_dropping(
    config: Config,
    env: dict[str, str],
    project: Path,
    central: Path,
    central_commit: CentralCommit,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = central_commit(publish(1))
    sync.pull(config, workspace_root=project, env=env, include_global=False)
    central_commit(publish(2))
    (project / ".kiro" / "steering" / "a.md").unlink()  # the cached copy puts it back
    server = DroppingServer(monkeypatch, failures=1000, verbs=("fetch",))
    with caplog.at_level(logging.WARNING):
        result = sync.pull(config, workspace_root=project, env=env, include_global=False)
    assert len(server.calls) == config.git.retries + 1
    assert result.offline
    assert result.commit == first
    assert "applying the cached copy" in caplog.text
    for name in NAMES:
        assert (project / ".kiro" / "steering" / name).read_text() == doc(name, 1)

    # Without the fallback the same outage is a clean GitError naming the cause.
    path = Path(str(config.paths.cache_dir)).parent / "no-fallback.yaml"
    path.write_text(
        f"remote:\n  url: {central}\n  allow_local: true\n"
        f"paths:\n  cache_dir: {config.paths.cache_dir}\n"
        "git:\n  retry_backoff_seconds: 0\n  retry_max_backoff_seconds: 0\n"
        "sync:\n  offline_fallback: false\n",
        encoding="utf-8",
    )
    strict = load_config(env=env, explicit=path)
    with pytest.raises(GitError, match="hung up unexpectedly"):
        sync.pull(strict, workspace_root=project, env=env, include_global=False)


# --- full disk and read only file system ---------------------------------------------------


class _FailingHandle:
    """A file handle that writes half of what it is given, then reports ``err``."""

    def __init__(self, handle: IO[bytes], err: int) -> None:
        self.handle = handle
        self.err = err

    def write(self, data: bytes) -> int:
        self.handle.write(data[: len(data) // 2])
        self.handle.flush()
        raise OSError(self.err, os.strerror(self.err))

    def flush(self) -> None:
        self.handle.flush()

    def fileno(self) -> int:
        return self.handle.fileno()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.handle.close()


class DiskFault:
    """Fail steering writes after ``after`` successful ones.

    ``at="write"`` fails inside :func:`steering._atomic_write` after its temporary file
    exists (a full disk); ``at="create"`` fails creating the temporary file (a read only
    file system refuses the open).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, err: int, *, after: int, at: str) -> None:
        self.err = err
        self.after = after
        self.at = at
        self.attempts = 0
        self.failed: list[str] = []
        self._fds: dict[int, str] = {}
        real_mkstemp = tempfile.mkstemp
        real_fdopen = os.fdopen

        def mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
            prefix = str(kwargs.get("prefix", ""))
            steering_file = prefix.startswith(".") and prefix.endswith(".md.")
            if steering_file:
                self.attempts += 1
                if self.attempts > self.after and self.at == "create":
                    self.failed.append(prefix[1:-1])
                    raise OSError(self.err, os.strerror(self.err), str(kwargs.get("dir")))
            fd, name = real_mkstemp(*args, **kwargs)
            if steering_file and self.attempts > self.after and self.at == "write":
                self._fds[fd] = prefix[1:-1]
            return fd, name

        def fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
            handle = real_fdopen(fd, *args, **kwargs)
            if fd in self._fds:
                self.failed.append(self._fds.pop(fd))
                return _FailingHandle(handle, self.err)
            return handle

        monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
        monkeypatch.setattr(os, "fdopen", fdopen)


@pytest.fixture
def in_project(
    project: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, central: Path
) -> Path:
    monkeypatch.chdir(project)
    monkeypatch.setenv("STEERSYNC_CONFIG", str(config_file))
    return project


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.rglob("*") if p.name.endswith(".tmp"))


@pytest.mark.parametrize(
    ("err", "at", "words"),
    [
        (errno.ENOSPC, "write", "No space left on device"),
        (errno.EROFS, "create", "Read-only file system"),
    ],
    ids=["full-disk", "read-only"],
)
def test_pull_on_a_failing_disk_is_clean_and_recovers(
    in_project: Path,
    central_commit: CentralCommit,
    monkeypatch: pytest.MonkeyPatch,
    err: int,
    at: str,
    words: str,
) -> None:
    runner = CliRunner()
    central_commit(publish(1))
    first = runner.invoke(main, ["pull", "--no-global"])
    assert first.exit_code == 0, first.output
    target = in_project / ".kiro" / "steering"
    central_commit(publish(2))

    with monkeypatch.context() as patch:
        fault = DiskFault(patch, err, after=2, at=at)
        failed = runner.invoke(main, ["pull", "--no-global"])
    assert failed.exit_code != 0
    assert fault.failed == ["c.md"]
    output = failed.output
    assert os.strerror(err) in output or words in output
    assert "Traceback" not in output
    assert failed.exception is None or isinstance(failed.exception, SystemExit)
    assert _leftovers(target) == []
    # Every file is whole: either the new version or the old one, never half written.
    for name in NAMES:
        expected = doc(name, 2) if name in ("a.md", "b.md") else doc(name, 1)
        assert (target / name).read_text() == expected

    recovered = runner.invoke(main, ["pull", "--no-global"])
    assert recovered.exit_code == 0, recovered.output
    assert "locally modified" not in recovered.output
    for name in NAMES:
        assert (target / name).read_text() == doc(name, 2)
    assert _leftovers(target) == []
    again = runner.invoke(main, ["pull", "--no-global", "--json"])
    assert again.exit_code == 0, again.output
    plans = json.loads(again.stdout)["scopes"]["workspace"]
    assert all(not item["plan"]["conflict"] for item in plans.values())
    assert set(NAMES) <= set(plans["steering"]["plan"]["unchanged"])
