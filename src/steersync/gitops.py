"""Thin, safe wrapper around the git binary.

All calls use argument lists, never a shell, and run with interactive prompts
disabled so hooks and MCP servers fail fast instead of hanging.
"""

import base64
import codecs
import contextvars
import getpass
import io
import locale
import logging
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, NamedTuple, ParamSpec, TypeVar, cast
from urllib.parse import urlsplit

from steersync.config import Config, GitLabConfig, validate_remote_url
from steersync.errors import GitError
from steersync.logging_utils import redact
from steersync.progress import parse_git_progress
from steersync.retry import RetryEvent, RetryPolicy, backoff_delay

log = logging.getLogger(__name__)
# Module level (not PEP 695) so code scanning reads carrying_stop correctly.
_P = ParamSpec("_P")
_R = TypeVar("_R")

ZERO_OID_RE = re.compile(r"^0{40}(0{24})?$")
_UNSAFE_COMPONENT = re.compile(r"[^A-Za-z0-9._-]+")
_UNSAFE_REF_CHARS = re.compile(r"[^A-Za-z0-9._/-]+")
_SCRUBBED_ENV_PREFIXES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE")
_CREDENTIAL_IN_URL = re.compile(r"(?<=://)[^/@\s]+@")
_TRANSIENT_RE = re.compile(
    r"could not resolve host|connection (?:timed out|reset|refused|closed)|operation timed out"
    r"|timed out after|early eof|the remote end hung up|rpc failed|unexpected disconnect"
    r"|http(?:/[0-9.]+)? 5\d\d|returned error: 5\d\d|error: 5\d\d|temporary failure"
    r"|ssh: connect to host|gnutls_handshake|ssl_read|tls connection was non-properly terminated"
    # ssh's own ConnectTimeout, and routes that come and go on Wi-Fi or VPN
    r"|connection to \S+ port \d+ timed out|no route to host|network is unreachable",
    re.IGNORECASE | re.MULTILINE,
)
# How long to wait for the output readers after the process ended or was killed.
_READER_JOIN_SECONDS = 5.0
_CHUNK = 4096
# How often the waiting thread looks at the clock while no progress arrives.
_POLL_SECONDS = 0.1

# (stage, fraction) for every progress line git prints while it runs.
GitProgress = Callable[[str, float], None]

# A server that does not support push options drops the connection, so git also prints
# "the remote end hung up"; that rejection is permanent and must not be retried.
_PERMANENT_RE = re.compile(r"push options", re.IGNORECASE)
# Credentials refused: never transient, so never retried; auth_hint says what to do.
_HTTPS_AUTH_RE = re.compile(
    r"authentication failed|http basic: access denied|could not read username", re.IGNORECASE
)
_SSH_KEY_RE = re.compile(r"permission denied \(publickey", re.IGNORECASE)
_SSH_PORT_RE = re.compile(r"port 22\b.*(?:timed out|connection refused)", re.IGNORECASE)
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})
_SCP_LIKE = re.compile(r"^(?:(?P<user>[^@/\s]+)@)?(?P<host>[^@:/\s\\]+):")
_DEFAULT_TOKEN_ENV = GitLabConfig().token_env


class GitResult(NamedTuple):
    """Result of a git invocation."""

    returncode: int
    stdout: str
    stderr: str


class PrePushRef(NamedTuple):
    """One line of the pre-push hook stdin contract from githooks(5)."""

    local_ref: str
    local_oid: str
    remote_ref: str
    remote_oid: str

    @property
    def is_delete(self) -> bool:
        return bool(ZERO_OID_RE.match(self.local_oid))


def redact_url(url: str) -> str:
    """Strip user info from URLs before they reach logs."""
    return _CREDENTIAL_IN_URL.sub("***@", url)


def is_transient(message: str) -> bool:
    """Return True when a git error message looks like a temporary network or server fault."""
    if any(p.search(message) for p in (_PERMANENT_RE, _HTTPS_AUTH_RE, _SSH_KEY_RE)):
        return False
    return bool(_TRANSIENT_RE.search(message))


def git_retry_policy(config: Config, retries: int) -> RetryPolicy:
    """The shared retry policy for a git network call allowing ``retries`` retries."""
    return RetryPolicy(
        attempts=retries + 1,
        base_delay=config.git.retry_backoff_seconds,
        max_delay=config.git.retry_max_backoff_seconds,
    )


# Fail fast when a host is unreachable (a firewalled port 22 otherwise hangs until the git
# timeout, then again on every retry) and notice a connection that stalls mid transfer.
DEFAULT_SSH_COMMAND = (
    "ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4"
)


# --- the running git processes ---------------------------------------------------------------
#
# The one piece of shared mutable state in steersync: every git process while it runs, with
# the stop event of the call that started it (None outside a stoppable call), so a closing
# MCP server, a cancelled or timed out tool call or a quitting fleet application can end the
# process group instead of leaving git and ssh behind.

_RUNNING: dict[subprocess.Popen[Any], threading.Event | None] = {}
_RUNNING_LOCK = threading.Lock()
_STOP: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "steersync_git_stop", default=None
)


@contextmanager
def stoppable(stop: threading.Event) -> Generator[None]:
    """Run the block as one stoppable call: ``terminate_running(stop)`` ends the git it runs,
    and once ``stop`` is set it starts no further git."""
    token = _STOP.set(stop)
    try:
        yield
    finally:
        _STOP.reset(token)


def carrying_stop(func: Callable[_P, _R]) -> Callable[_P, _R]:  # noqa: UP047
    """``func`` bound to the caller's stoppable call, for a thread pool to run.

    A pool thread does not inherit the caller's context, so without this the git it starts
    would not end with the call.
    """
    stop = _STOP.get()

    def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        if stop is None:
            return func(*args, **kwargs)
        with stoppable(stop):
            return func(*args, **kwargs)

    return run


def _stopped() -> bool:
    stop = _STOP.get()
    return stop is not None and stop.is_set()


@contextmanager
def _registered(process: subprocess.Popen[Any], *, posix: bool) -> Generator[None]:
    stop = _STOP.get()
    with _RUNNING_LOCK:
        _RUNNING[process] = stop
        late = stop is not None and stop.is_set()
    if late:  # stopped between the check and the start
        _kill_group(process, posix=posix)
    try:
        yield
    finally:
        with _RUNNING_LOCK:
            _RUNNING.pop(process, None)


def terminate_running(stop: threading.Event | None = None) -> int:
    """End the process group of every running git process and return how many.

    With ``stop``, only the processes of that stoppable call, which also starts no further
    git (:func:`stoppable`). The git call then fails with "was stopped".
    """
    with _RUNNING_LOCK:
        if stop is not None:
            stop.set()
        targets = [p for p, owner in _RUNNING.items() if stop is None or owner is stop]
    for process in targets:
        _kill_group(process, posix=os.name == "posix")
    if targets:
        log.debug("ended %d running git process(es)", len(targets))
    return len(targets)


def _execute(
    command: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    input: str | None,  # noqa: A002 - mirrors subprocess.run
    stdin: int | None,
    timeout: float,
    on_progress: GitProgress | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``command`` like ``subprocess.run``, but end its whole process group on timeout.

    git starts ssh (and credential helpers) as children; killing only git leaves them
    behind, holding the connection open. On POSIX the command runs in its own session so
    the group can be killed; on Windows the git process is killed.

    With ``on_progress`` standard error is read while the process runs and every progress
    line git prints is reported; the complete output is still returned.
    """
    if on_progress is not None:
        return _execute_streaming(
            command,
            cwd=cwd,
            env=env,
            input=input,
            stdin=stdin,
            timeout=timeout,
            on_progress=on_progress,
        )
    posix = os.name == "posix"
    with (
        subprocess.Popen(  # nosec B603 - argument list, no shell
            list(command),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE if input is not None else stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=posix,
        ) as process,
        _registered(process, posix=posix),
    ):
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(process, posix=posix)
            process.communicate()
            raise
    return subprocess.CompletedProcess(list(command), process.returncode, stdout, stderr)


def split_progress(buffer: str) -> tuple[list[str], str]:
    """Split git's standard error into complete lines and the unfinished rest.

    git redraws a progress line by ending it with a carriage return, so a line ends at
    either ``\r`` or ``\n``. Empty lines are dropped.
    """
    pieces = re.split(r"[\r\n]", buffer)
    rest = pieces.pop()
    return [piece for piece in pieces if piece], rest


def _universal(text: str) -> str:
    """Line endings as ``text=True`` reads them."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _decoder() -> codecs.IncrementalDecoder:
    return codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace")


def _drain(stream: IO[bytes], sink: list[str]) -> None:
    decoder = _decoder()
    while chunk := stream.read(_CHUNK):
        sink.append(decoder.decode(chunk))
    sink.append(decoder.decode(b"", final=True))


_Progress = tuple[str, float] | None  # None: standard error closed


def _stream_progress(
    stream: io.BufferedReader, sink: list[str], events: queue.SimpleQueue[_Progress]
) -> None:
    """Read standard error as it comes; queue every progress line, then ``None``."""
    decoder = _decoder()
    pending = ""
    try:
        while True:
            chunk = stream.read1(_CHUNK)  # whatever is there, without waiting for a full chunk
            text = decoder.decode(chunk, final=not chunk)
            sink.append(text)
            lines, pending = split_progress(pending + text)
            for line in [*lines, *([pending] if not chunk and pending else [])]:
                parsed = parse_git_progress(line)
                if parsed is not None:
                    events.put(parsed)
            if not chunk:
                break
    finally:
        events.put(None)


def _deliver(progress: tuple[str, float], on_progress: GitProgress) -> None:
    try:
        on_progress(*progress)
    except Exception:  # a display must never break git
        log.debug("progress callback failed", exc_info=True)


def _pump(events: queue.SimpleQueue[_Progress], deadline: float, on_progress: GitProgress) -> bool:
    """Deliver progress until standard error closes; False when the deadline passed first."""
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            event = events.get(timeout=min(remaining, _POLL_SECONDS))
        except queue.Empty:
            continue
        if event is None:
            return True
        _deliver(event, on_progress)
    return False


def _wait_until(process: subprocess.Popen[bytes], deadline: float) -> bool:
    try:
        process.wait(timeout=max(deadline - time.monotonic(), 0.001))
    except subprocess.TimeoutExpired:
        return False
    return True


def _execute_streaming(
    command: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    input: str | None,  # noqa: A002 - mirrors subprocess.run
    stdin: int | None,
    timeout: float,
    on_progress: GitProgress,
) -> subprocess.CompletedProcess[str]:
    """:func:`_execute` with standard error read line by line while git runs.

    One thread drains standard output and one reads standard error, so neither pipe fills
    up. The progress lines come back through a queue, so ``on_progress`` runs on the
    calling thread, which also keeps the timeout and ends the process group on expiry.
    Plain blocking reads on pipes work the same on POSIX and Windows.
    """
    posix = os.name == "posix"
    deadline = time.monotonic() + timeout
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    events: queue.SimpleQueue[_Progress] = queue.SimpleQueue()
    with (
        subprocess.Popen(  # nosec B603 - argument list, no shell
            list(command),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE if input is not None else stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=posix,
        ) as process,
        _registered(process, posix=posix),
    ):
        readers = [
            threading.Thread(target=_drain, args=(process.stdout, stdout_parts), daemon=True),
            threading.Thread(
                target=_stream_progress,
                args=(cast(io.BufferedReader, process.stderr), stderr_parts, events),
                daemon=True,
            ),
        ]
        for reader in readers:
            reader.start()
        if input is not None and process.stdin is not None:
            try:
                process.stdin.write(input.encode(locale.getpreferredencoding(False)))
                process.stdin.close()
            except BrokenPipeError:  # pragma: no cover - git exited before reading
                pass
        try:
            finished = _pump(events, deadline, on_progress) and _wait_until(process, deadline)
            if not finished:
                _kill_group(process, posix=posix)
                process.wait()
        finally:
            for reader in readers:
                reader.join(_READER_JOIN_SECONDS)
    if not finished:
        raise subprocess.TimeoutExpired(list(command), timeout)
    return subprocess.CompletedProcess(
        list(command),
        process.returncode,
        _universal("".join(stdout_parts)),
        _universal("".join(stderr_parts)),
    )


def _kill_group(process: subprocess.Popen[str] | subprocess.Popen[bytes], *, posix: bool) -> None:
    if posix:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            process.kill()
    else:  # pragma: no cover - Windows
        process.kill()


def git_environment(
    base: Mapping[str, str],
    *,
    hooks_dir: Path | None = None,
    extra_config: Sequence[tuple[str, str]] = (),
) -> dict[str, str]:
    """Build the environment for git subprocesses.

    Keeps the caller's SSH agent, credential helper and proxy settings, disables
    prompts, and removes variables that would redirect git at the wrong repository.
    ``hooks_dir`` and ``extra_config`` become ``GIT_CONFIG_KEY_<n>`` pairs after any the
    caller already set, so configuration never has to go on the command line.
    """
    env = {k: v for k, v in base.items() if not k.startswith(_SCRUBBED_ENV_PREFIXES)}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = env.get("GIT_SSH_COMMAND", DEFAULT_SSH_COMMAND)
    env["LC_ALL"] = "C"
    env["STEERSYNC_ACTIVE"] = "1"
    pairs = [("core.hooksPath", str(hooks_dir))] if hooks_dir is not None else []
    return _with_config(env, [*pairs, *extra_config])


def _with_config(env: Mapping[str, str], pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
    """``env`` with ``pairs`` appended to its ``GIT_CONFIG_COUNT`` list."""
    result = dict(env)
    if not pairs:
        return result
    count = result.get("GIT_CONFIG_COUNT", "0")
    start = int(count) if count.isdigit() else 0
    for offset, (key, value) in enumerate(pairs):
        result[f"GIT_CONFIG_KEY_{start + offset}"] = key
        result[f"GIT_CONFIG_VALUE_{start + offset}"] = value
    result["GIT_CONFIG_COUNT"] = str(start + len(pairs))
    return result


def _https_origin(url: str) -> str | None:
    """``https://host[:port]`` of an HTTPS URL, without user info; None for any other URL."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    try:
        port = parts.port
    except ValueError:
        return None
    return f"https://{host}:{port}" if port else f"https://{host}"


def https_auth_env(url: str, token: str, *, start: int = 0) -> dict[str, str]:
    """The ``GIT_CONFIG_KEY_<start>`` pair that sends ``token`` to the host of ``url`` only.

    Empty unless ``url`` is HTTPS and ``token`` is set. The header is scoped with git's
    ``http.<url>.extraHeader``, so git never sends it to another host, and it is passed
    through the environment, so it never appears in a process listing. The caller sets
    ``GIT_CONFIG_COUNT``. GitLab accepts any user name with a token.
    """
    origin = _https_origin(url)
    if origin is None or not token:
        return {}
    credential = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
    return {
        f"GIT_CONFIG_KEY_{start}": f"http.{origin}/.extraHeader",
        f"GIT_CONFIG_VALUE_{start}": f"Authorization: Basic {credential}",
    }


def token_auth_config(config: Config, env: Mapping[str, str]) -> list[tuple[str, str]]:
    """The token header for the central host as a configuration pair, or nothing.

    Only with ``git.https_token_auth`` on, an HTTPS ``remote.url`` and a token in the
    ``gitlab.token_env`` variable.
    """
    if not config.git.https_token_auth:
        return []
    found = https_auth_env(config.remote.url, env.get(config.gitlab.token_env, "").strip())
    return [(found["GIT_CONFIG_KEY_0"], found["GIT_CONFIG_VALUE_0"])] if found else []


def _with_token_auth(config: Config, env: Mapping[str, str]) -> tuple[Mapping[str, str], bool]:
    """``env`` with the token header for the central host when token authentication is on.

    git's own trace redaction is forced on, so ``GIT_TRACE_CURL`` cannot print the header.
    """
    pairs = token_auth_config(config, env)
    if not pairs:
        return env, False
    if pairs[0][0] in env.values():  # already composed by the caller
        return env, True
    return {**_with_config(env, pairs), "GIT_TRACE_REDACT": "1"}, True


def remote_host(url: str) -> str | None:
    """The host (with any port for HTTPS) of a remote URL; None for a local path."""
    candidate = url.strip()
    if "://" not in candidate:
        return _scp_host(candidate)
    parts = urlsplit(candidate)
    if parts.scheme == "file" or not parts.hostname:
        return None
    origin = _https_origin(candidate)
    return origin.removeprefix("https://") if origin else parts.hostname


def _scp_host(url: str) -> str | None:
    """The host of ``[user@]host:path``; None for anything else, a Windows drive included."""
    match = _SCP_LIKE.match(url)
    if match is None or (match.group("user") is None and len(match.group("host")) == 1):
        return None
    return match.group("host")


def _is_ssh(url: str) -> bool:
    candidate = url.strip()
    if "://" in candidate:
        return urlsplit(candidate).scheme in _SSH_SCHEMES
    return _scp_host(candidate) is not None


def auth_hint(
    stderr: str, url: str, *, token_env: str = _DEFAULT_TOKEN_ENV, token_auth: bool = False
) -> str | None:
    """What to do when git could not authenticate to, or reach, ``url``; None otherwise.

    ``token_auth`` says whether the token header was sent with the failing call.
    """
    host = remote_host(url)
    if host is None:
        return None
    if _https_origin(url) is not None and _HTTPS_AUTH_RE.search(stderr):
        if token_auth:
            return (
                f"the token in ${token_env} was refused by {host}: check that it has not "
                "expired and has the api or write_repository scope"
            )
        return (
            f"git has no credential for {host}: configure a git credential helper and sign "
            f"in once, or set git.https_token_auth: true and export ${token_env} (a token "
            "with the api or write_repository scope)"
        )
    if not _is_ssh(url):
        return None
    try:
        https = f"https://{host}/{project_path_from_url(url)}.git"
    except GitError:
        https = f"https://{host}/<group>/<project>.git"
    if _SSH_KEY_RE.search(stderr):
        return (
            f"no SSH key was accepted by {host}: load a key into ssh-agent, "
            f"or use the HTTPS URL {https}"
        )
    if _SSH_PORT_RE.search(stderr):
        return (
            f"port 22 to {host} is blocked: use the HTTPS URL {https} "
            f"(steersync setup --remote {https})"
        )
    return None


def _explain(config: Config, detail: str, stderr: str, url: str, *, token_auth: bool) -> str:
    """git's failure ``detail``, redacted, followed by a hint when one applies."""
    text = redact(redact_url(detail))
    hint = auth_hint(stderr, url, token_env=config.gitlab.token_env, token_auth=token_auth)
    return f"{text}; {hint}" if hint else text


def _url_argument(config: Config, args: Sequence[str]) -> str:
    """The remote URL a git command names after ``--``, else the central ``remote.url``."""
    rest = list(args)
    if "--" in rest:
        after = rest[rest.index("--") + 1 :]
        if after and remote_host(after[0]) is not None:
            return after[0]
    return config.remote.url


def run_git(
    config: Config,
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    timeout: int | None = None,
    stdin: str | None = None,
    retries: int = 0,
    on_retry: Callable[[RetryEvent], None] | None = None,
    on_progress: GitProgress | None = None,
) -> GitResult:
    """Run git with hardened defaults and return its output.

    ``retries`` re-runs the command after transient network or server failures
    (including timeouts) with exponential backoff. Only idempotent network
    operations should pass a non zero value. Standard input is never inherited:
    when the caller is an MCP stdio server, inheriting it would let git read the
    protocol stream. ``on_progress`` receives each progress line while git runs; the
    caller asks git for them with ``--progress``.
    """
    base_env, token_auth = _with_token_auth(config, os.environ if env is None else env)
    command = [
        config.git.binary,
        "-c",
        "protocol.ext.allow=never",
        "-c",
        f"protocol.file.allow={'always' if config.remote.allow_local else 'never'}",
        "-c",
        "core.askPass=",
        *args,
    ]
    name = args[0] if args else ""
    log.debug("git %s (cwd=%s)", " ".join(redact_url(a) for a in args), cwd)
    attempt = 0
    while True:
        if _stopped():
            raise GitError(f"git {name} was stopped")
        try:
            completed = _execute(
                command,
                cwd=cwd,
                env=base_env,
                input=stdin,
                stdin=None if stdin is not None else subprocess.DEVNULL,
                timeout=timeout or config.git.timeout_seconds,
                on_progress=on_progress,
            )
        except FileNotFoundError as exc:
            msg = f"git binary not found: {config.git.binary}"
            raise GitError(msg) from exc
        except subprocess.TimeoutExpired as exc:
            if attempt < retries and not _stopped():
                attempt = _wait_before_retry(config, name, attempt, retries, "timed out", on_retry)
                continue
            msg = f"git {name} timed out after {exc.timeout:.0f}s"
            raise GitError(msg) from exc
        if _stopped():
            raise GitError(f"git {name} was stopped")
        result = GitResult(completed.returncode, completed.stdout, completed.stderr)
        if result.returncode != 0 and attempt < retries and is_transient(result.stderr):
            attempt = _wait_before_retry(
                config, name, attempt, retries, result.stderr.strip(), on_retry
            )
            continue
        break
    if check and result.returncode != 0:
        detail = _explain(
            config,
            without_advice(result.stderr) or result.stdout.strip(),
            result.stderr,
            _url_argument(config, args),
            token_auth=token_auth,
        )
        msg = f"git {name} failed ({result.returncode}): {detail}"
        raise GitError(msg)
    return result


# git's generic advice after a failed network call; the cause is on another line.
_ADVICE = (
    "fatal: could not read from remote repository",
    "please make sure you have the correct access rights",
    "and the repository exists",
)


def without_advice(output: str) -> str:
    """git's error output without the generic "could not read from remote" advice."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    useful = [line for line in lines if not line.lower().startswith(_ADVICE)]
    return "\n".join(useful or lines)


def failure_reason(stderr: str) -> str:
    """The line of git's error output that says what went wrong."""
    return (without_advice(stderr).splitlines() or ["unknown"])[0]


def _wait_before_retry(
    config: Config,
    name: str,
    attempt: int,
    retries: int,
    reason: str,
    on_retry: Callable[[RetryEvent], None] | None,
) -> int:
    delay = backoff_delay(git_retry_policy(config, retries), attempt)
    detail = redact_url(failure_reason(reason))
    log.warning(
        "git %s failed transiently (%s); retry %d in %.1fs", name, detail, attempt + 1, delay
    )
    if on_retry is not None:
        on_retry(RetryEvent(f"git {name}", attempt + 1, retries + 1, delay, detail))
    stop = _STOP.get()
    if stop is None:
        time.sleep(delay)
    else:  # a stopped call does not sit out the backoff
        stop.wait(delay)
    return attempt + 1


def git_version(config: Config, env: Mapping[str, str] | None = None) -> str:
    return run_git(config, ["--version"], env=env).stdout.strip()


def repo_toplevel(config: Config, start: Path, env: Mapping[str, str] | None = None) -> Path | None:
    """Return the working tree root containing ``start`` or ``None`` outside a repository."""
    result = run_git(config, ["rev-parse", "--show-toplevel"], cwd=start, env=env, check=False)
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


def git_dir(config: Config, repo: Path, env: Mapping[str, str] | None = None) -> Path:
    out = run_git(config, ["rev-parse", "--git-dir"], cwd=repo, env=env).stdout.strip()
    path = Path(out)
    return path if path.is_absolute() else (repo / path).resolve()


def remote_url(
    config: Config, repo: Path, name: str = "origin", env: Mapping[str, str] | None = None
) -> str | None:
    """The URL configured for remote ``name``, before ``url.<base>.insteadOf`` rewriting.

    The project slug comes from this URL, so a mirror or protocol rewrite in the user's git
    configuration does not change which project directory is synced.
    """
    configured = run_git(
        config, ["config", "--get", f"remote.{name}.url"], cwd=repo, env=env, check=False
    )
    if configured.returncode == 0 and configured.stdout.strip():
        return configured.stdout.strip()
    result = run_git(config, ["remote", "get-url", name], cwd=repo, env=env, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def remote_for_url(
    config: Config, repo: Path, url: str, env: Mapping[str, str] | None = None
) -> str | None:
    """Name of the remote whose configured or rewritten URL is ``url``.

    git hands a pre-push hook the URL after ``insteadOf`` rewriting; this maps it back to
    the remote, whose configured URL then gives the project slug.
    """
    names = run_git(config, ["remote"], cwd=repo, env=env, check=False)
    if names.returncode != 0:
        return None
    for name in names.stdout.split():
        candidates = {remote_url(config, repo, name, env=env)}
        for args in (["remote", "get-url", name], ["remote", "get-url", "--push", name]):
            result = run_git(config, args, cwd=repo, env=env, check=False)
            if result.returncode == 0:
                candidates.add(result.stdout.strip())
        if url in candidates:
            return name
    return None


def config_value(
    config: Config, repo: Path | None, key: str, env: Mapping[str, str] | None = None
) -> str | None:
    result = run_git(config, ["config", "--get", key], cwd=repo, env=env, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def project_path_from_url(url: str) -> str:
    """Derive ``group/subgroup/project`` from any supported remote URL."""
    candidate = url.strip()
    parts = urlsplit(candidate)
    if parts.scheme in {"ssh", "https", "http", "git", "git+ssh", "ssh+git", "file"}:
        path = parts.path
    elif candidate.startswith("/"):
        path = candidate
    elif ":" in candidate:
        path = candidate.split(":", 1)[1]
    else:
        path = candidate
    path = path.strip("/")
    path = path.removesuffix(".git").rstrip("/")
    if parts.scheme == "file" or candidate.startswith("/"):
        path = path.rsplit("/", 1)[-1]
    if not path:
        msg = f"cannot derive a project path from remote URL {redact_url(url)}"
        raise GitError(msg)
    return path


def slugify_component(component: str) -> str:
    """Make a single path component safe for directory and ref names."""
    cleaned = _UNSAFE_COMPONENT.sub("-", component).strip("-.")
    cleaned = cleaned.removesuffix(".lock")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    return cleaned.lower()


def project_slug(url: str) -> str:
    """Return a sanitised ``group/subgroup/project`` slug for a remote URL."""
    components = [slugify_component(c) for c in project_path_from_url(url).split("/")]
    kept = [c for c in components if c]
    if not kept:
        msg = f"remote URL {redact_url(url)} yields an empty project slug"
        raise GitError(msg)
    return "/".join(kept)


_USER_ID_RE = re.compile(r"[^a-z0-9-]+")


def _user_candidate(
    source: str, config: Config, repo: Path | None, env: Mapping[str, str]
) -> str | None:
    if source == "os":
        login = env.get("USER") or env.get("LOGNAME") or env.get("USERNAME") or _login_name()
        return account_name(login) if login else None
    if source == "email":
        email = config_value(config, repo, "user.email", env=env)
        return email.split("@", 1)[0] if email else None
    if source == "name":
        return config_value(config, repo, "user.name", env=env)
    return None


def account_name(login: str) -> str:
    """The account without its domain: a domain joined Linux or Windows login
    (``jdoe@corp.example.com``, ``CORP\\jdoe``) becomes ``jdoe``."""
    return login.rsplit("\\", 1)[-1].split("@", 1)[0] or login


def _login_name() -> str | None:
    try:
        return getpass.getuser()
    except OSError, KeyError, ImportError:  # pragma: no cover - platform dependent
        return None


def current_user_id(config: Config, repo: Path | None, env: Mapping[str, str]) -> str:
    """Return a short identifier for the current user suitable for branch names.

    Sources are tried in the order of ``branch.user_from``: the operating system
    user name without any domain, the local part of the git ``user.email``, the git
    ``user.name``.
    The result is lowercase letters, digits and dashes only.
    """
    for source in config.branch.user_from:
        candidate = _user_candidate(source, config, repo, env)
        if not candidate:
            continue
        slug = _USER_ID_RE.sub("-", candidate.strip().lower()).strip("-")
        slug = re.sub(r"-{2,}", "-", slug)[:40].strip("-")
        if slug:
            return slug
    return "user"


def sanitise_ref(name: str) -> str:
    """Sanitise a candidate ref name per git-check-ref-format rules."""
    cleaned = _UNSAFE_REF_CHARS.sub("-", name)
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    cleaned = cleaned.replace("@{", "-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    parts = [p.strip(".").removesuffix(".lock") for p in cleaned.split("/")]
    cleaned = "/".join(p for p in parts if p)
    return cleaned.strip("-/.")[:200]


def build_branch_name(config: Config, *, project: str, user: str, content_hash: str) -> str:
    """Render and sanitise the proposal branch name."""
    short_hash = content_hash[: config.branch.hash_length]
    rendered = config.branch.template.format(project=project, user=user, hash=short_hash)
    name = sanitise_ref(rendered)
    if not name or name == "@":
        msg = "branch template produced an invalid ref name"
        raise GitError(msg)
    return name


def check_ref_format(config: Config, name: str, env: Mapping[str, str] | None = None) -> bool:
    result = run_git(config, ["check-ref-format", "--branch", name], env=env, check=False)
    return result.returncode == 0


def render_push_options(
    config: Config, *, project: str, user: str, content_hash: str, title: str = ""
) -> list[str]:
    values = {
        "title": title or f"Kiro config: {project}",
        "default_branch": config.remote.default_branch,
        "project": project,
        "user": user,
        "hash": content_hash[: config.branch.hash_length],
    }
    return [option.format(**values) for option in config.remote.push_options]


def remote_branch_exists(
    config: Config, url: str, branch: str, env: Mapping[str, str] | None = None
) -> bool:
    """Return True when ``refs/heads/<branch>`` exists on the remote."""
    result = run_git(
        config,
        ["ls-remote", "--exit-code", "--heads", "--", url, f"refs/heads/{branch}"],
        env=env,
        check=False,
        retries=config.git.retries,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 2:
        return False
    detail = _explain(
        config,
        without_advice(result.stderr),
        result.stderr,
        url,
        token_auth=bool(token_auth_config(config, os.environ if env is None else env)),
    )
    msg = f"ls-remote failed ({result.returncode}): {detail}"
    raise GitError(msg)


def list_remote_branches(
    config: Config,
    url: str,
    pattern: str,
    env: Mapping[str, str] | None = None,
    *,
    on_retry: Callable[[RetryEvent], None] | None = None,
) -> list[str]:
    """Return the remote branch names matching a glob such as ``kiro-config/acme/api/*``."""
    result = run_git(
        config,
        ["ls-remote", "--heads", "--", url, f"refs/heads/{pattern}"],
        env=env,
        retries=config.git.retries,
        on_retry=on_retry,
    )
    names: list[str] = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].startswith("refs/heads/"):
            names.append(fields[1].removeprefix("refs/heads/"))
    return sorted(names)


def remote_head_oid(
    config: Config, url: str, branch: str, env: Mapping[str, str] | None = None
) -> str | None:
    result = run_git(
        config,
        ["ls-remote", "--heads", "--", url, f"refs/heads/{branch}"],
        env=env,
        retries=config.git.retries,
    )
    first = result.stdout.strip().splitlines()[:1]
    return first[0].split()[0] if first else None


def fetch_branch(
    config: Config,
    repo: Path,
    *,
    url: str,
    branch: str,
    into: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Fetch ``refs/heads/<branch>`` of ``url`` into the local ref ``into`` (forced)."""
    run_git(
        config,
        ["fetch", "--quiet", "--no-tags", "--", url, f"+refs/heads/{branch}:{into}"],
        cwd=repo,
        env=env,
        retries=config.git.retries,
    )


def tree_of(config: Config, repo: Path, rev: str, env: Mapping[str, str] | None = None) -> str:
    """The tree id of commit ``rev``."""
    return run_git(config, ["rev-parse", f"{rev}^{{tree}}"], cwd=repo, env=env).stdout.strip()


def ensure_cache_clone(
    config: Config,
    *,
    url: str,
    cache_dir: Path,
    env: Mapping[str, str] | None = None,
    on_progress: GitProgress | None = None,
) -> Path:
    """Clone the central repository into the cache or refresh an existing clone.

    The clone is shallow and single branch. On every call the default branch is
    reset to the remote tip so the cache never carries stale local state. A cache
    that cannot be refreshed for a non transient reason (corruption, an
    interrupted clone, a rewritten default branch) is deleted and cloned again.
    ``on_progress`` receives git's progress while the clone or fetch runs.
    """
    validate_remote_url(
        url, allowed_hosts=config.remote.allowed_hosts, allow_local=config.remote.allow_local
    )
    if (cache_dir / ".git").is_dir():
        try:
            _refresh_clone(config, url=url, cache_dir=cache_dir, env=env, on_progress=on_progress)
        except GitError as exc:
            if is_transient(str(exc)):
                raise
            log.warning("cache clone %s is unusable (%s); recreating it", cache_dir, exc)
        else:
            return cache_dir
    remove_tree(cache_dir)
    cache_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        run_git(
            config,
            [
                "clone",
                _verbosity(on_progress),
                "--depth",
                str(config.git.clone_depth),
                "--single-branch",
                "--branch",
                config.remote.default_branch,
                "--no-tags",
                "--",
                url,
                str(cache_dir),
            ],
            env=env,
            retries=config.git.retries,
            on_progress=on_progress,
        )
    except GitError as exc:
        if "not found in upstream" in str(exc):
            branch = config.remote.default_branch
            msg = (
                f"the central repository {redact_url(url)} has no branch {branch!r}. A new "
                "GitLab project is empty until its first commit: create it with "
                "'Initialize repository with a README' (or push one commit to "
                f"{branch!r}), or set remote.default_branch to the branch it uses"
            )
            raise GitError(msg) from exc
        raise
    _reset_to_remote(config, cache_dir=cache_dir, env=env)
    return cache_dir


def _verbosity(on_progress: GitProgress | None) -> str:
    """``--progress`` when someone listens, ``--quiet`` otherwise."""
    return "--quiet" if on_progress is None else "--progress"


def _refresh_clone(
    config: Config,
    *,
    url: str,
    cache_dir: Path,
    env: Mapping[str, str] | None,
    on_progress: GitProgress | None = None,
) -> None:
    branch = config.remote.default_branch
    stored = remote_url(config, cache_dir, env=env)
    if stored != url:
        run_git(config, ["remote", "set-url", "origin", "--", url], cwd=cache_dir, env=env)
    run_git(
        config,
        [
            "fetch",
            *([] if on_progress is None else ["--progress"]),
            "--depth",
            str(config.git.clone_depth),
            "--prune",
            "--no-tags",
            "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        ],
        cwd=cache_dir,
        env=env,
        retries=config.git.retries,
        on_progress=on_progress,
    )
    _reset_to_remote(config, cache_dir=cache_dir, env=env)


def _reset_to_remote(config: Config, *, cache_dir: Path, env: Mapping[str, str] | None) -> None:
    branch = config.remote.default_branch
    lock = cache_dir / ".git" / "index.lock"
    if lock.exists():
        log.warning("removing stale %s left by an interrupted git process", lock)
        lock.unlink(missing_ok=True)
    run_git(
        config,
        ["checkout", "--quiet", "--force", "-B", branch, f"origin/{branch}"],
        cwd=cache_dir,
        env=env,
    )
    run_git(config, ["clean", "-fdqx"], cwd=cache_dir, env=env)


def reset_cache_clone(
    config: Config, *, cache_dir: Path, env: Mapping[str, str] | None = None
) -> None:
    """Put an existing cache clone back on its cached default branch without fetching."""
    _reset_to_remote(config, cache_dir=cache_dir, env=env)


def _clear_readonly(function: Callable[..., object], path: str, _: BaseException) -> None:
    """``rmtree`` error handler: git writes its objects read only, which Windows refuses to
    delete, so clear the read only bit and retry once."""
    os.chmod(path, stat.S_IWRITE)  # noqa: PTH101 - rmtree hands over a str path
    function(path)


def remove_tree(path: Path) -> None:
    """Delete a file or directory tree, including git's read only objects on Windows."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path, onexc=_clear_readonly)


def head_commit(config: Config, repo: Path, env: Mapping[str, str] | None = None) -> str:
    return run_git(config, ["rev-parse", "HEAD"], cwd=repo, env=env).stdout.strip()


def create_branch(
    config: Config, repo: Path, branch: str, start_point: str, env: Mapping[str, str] | None = None
) -> None:
    run_git(config, ["checkout", "--quiet", "-B", branch, start_point], cwd=repo, env=env)


def commit_paths(
    config: Config,
    repo: Path,
    *,
    paths: Sequence[str],
    message: str,
    author_name: str,
    author_email: str,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Stage ``paths`` and commit. Returns the new commit id or ``None`` if nothing changed."""
    run_git(config, ["add", "--all", "--", *paths], cwd=repo, env=env)
    staged = run_git(config, ["diff", "--cached", "--quiet"], cwd=repo, env=env, check=False)
    if staged.returncode == 0:
        return None
    run_git(
        config,
        [
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "commit",
            "--quiet",
            "--no-verify",
            "--no-gpg-sign",
            "--message",
            message,
        ],
        cwd=repo,
        env=env,
    )
    return head_commit(config, repo, env=env)


def push_branch(
    config: Config,
    repo: Path,
    *,
    url: str,
    branch: str,
    push_options: Sequence[str],
    env: Mapping[str, str] | None = None,
    on_progress: GitProgress | None = None,
    lease: str | None = None,
) -> tuple[GitResult, bool]:
    """Push ``branch`` to ``url`` with the given push options.

    Servers that do not advertise push options make git fail instead of ignoring
    them, so the push is retried once without options. The second element of the
    result says whether the options were delivered. ``on_progress`` receives git's
    progress while the push runs.

    ``lease`` replaces the remote branch only while it still points at that commit
    (``--force-with-lease``); ``""`` requires that the branch does not exist yet. ``None``
    is an ordinary push.
    """
    refspec = f"refs/heads/{branch}:refs/heads/{branch}"
    force = [] if lease is None else [f"--force-with-lease=refs/heads/{branch}:{lease}"]
    args = ["push", _verbosity(on_progress), "--no-verify", *force]
    for option in push_options:
        args.extend(["--push-option", option])
    args.extend(["--", url, refspec])
    result = run_git(
        config,
        args,
        cwd=repo,
        env=env,
        check=False,
        retries=config.git.retries,
        on_progress=on_progress,
    )
    if result.returncode == 0:
        return result, bool(push_options)
    if push_options and "push options" in result.stderr:
        log.warning("remote does not accept push options; pushing without them")
        retry = run_git(
            config,
            ["push", _verbosity(on_progress), "--no-verify", *force, "--", url, refspec],
            cwd=repo,
            env=env,
            retries=config.git.retries,
            on_progress=on_progress,
        )
        return retry, False
    detail = _explain(
        config,
        without_advice(result.stderr) or result.stdout.strip(),
        result.stderr,
        url,
        token_auth=bool(token_auth_config(config, os.environ if env is None else env)),
    )
    msg = f"git push failed ({result.returncode}): {detail}"
    raise GitError(msg)


def delete_remote_branch(
    config: Config,
    repo: Path,
    *,
    url: str,
    branch: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Delete ``refs/heads/<branch>`` on ``url``; a branch that is already gone is fine.

    ``repo`` is any local repository (git push needs one to run in), normally the cache.
    """
    result = run_git(
        config,
        ["push", "--quiet", "--no-verify", "--", url, f":refs/heads/{branch}"],
        cwd=repo,
        env=env,
        check=False,
        retries=config.git.retries,
    )
    if result.returncode == 0 or "remote ref does not exist" in result.stderr:
        return
    detail = _explain(
        config,
        without_advice(result.stderr) or result.stdout.strip(),
        result.stderr,
        url,
        token_auth=bool(token_auth_config(config, os.environ if env is None else env)),
    )
    msg = f"git push failed ({result.returncode}): {detail}"
    raise GitError(msg)


def parse_pre_push_stdin(text: str) -> list[PrePushRef]:
    """Parse the ref lines git feeds a pre-push hook on stdin."""
    refs: list[PrePushRef] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 4:
            refs.append(PrePushRef(*fields))
    return refs


def write_info_exclude(
    config: Config, repo: Path, pattern: str, env: Mapping[str, str] | None = None
) -> bool:
    """Append ``pattern`` to ``.git/info/exclude``. Returns True when a change was made."""
    exclude = git_dir(config, repo, env=env) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text("utf-8").splitlines() if exclude.is_file() else []
    if pattern in existing:
        return False
    with exclude.open("a", encoding="utf-8") as handle:
        if existing and existing[-1] != "":
            handle.write("\n")
        handle.write(f"# added by steersync\n{pattern}\n")
    return True


def hooks_dir(config: Config, repo: Path, env: Mapping[str, str] | None = None) -> Path:
    """Return the effective hooks directory for ``repo`` honouring core.hooksPath."""
    custom = config_value(config, repo, "core.hooksPath", env=env)
    if custom:
        path = Path(custom).expanduser()
        return path if path.is_absolute() else repo / path
    return git_dir(config, repo, env=env) / "hooks"
