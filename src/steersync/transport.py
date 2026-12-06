"""The transport check of ``steersync doctor``: how git reaches the central repository.

One line: the scheme and host, where the credential comes from, the proxy in effect and
whether ``git ls-remote`` reaches the default branch within ``git.probe_timeout_seconds``.
Nothing here prints or returns a credential: only where it comes from.
"""

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from steersync import gitops
from steersync.config import Config
from steersync.errors import GitError
from steersync.logging_utils import redact

_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


def scheme(url: str) -> str:
    """``https``, ``ssh`` or ``local`` for a remote URL."""
    if gitops.remote_host(url) is None:
        return "local"
    return "https" if urlsplit(url.strip()).scheme == "https" else "ssh"


def credential_source(config: Config, env: Mapping[str, str]) -> str:
    """Where git takes the credential for the central host from, never the credential."""
    url = config.remote.url
    kind = scheme(url)
    if kind == "local":
        return "not needed"
    if kind == "ssh":
        socket = env.get("SSH_AUTH_SOCK", "")
        return "ssh-agent" if socket and Path(socket).exists() else "no ssh-agent (key files only)"
    if config.git.https_token_auth:
        if gitops.token_auth_config(config, env):
            return f"token from ${config.gitlab.token_env}"
        return f"none (${config.gitlab.token_env} is not set)"
    helper = _urlmatch(config, env, "credential.helper", url)
    return f"credential helper {_helper_name(helper)}" if helper else "none (no git helper)"


def _helper_name(helper: str) -> str:
    """The helper's name only: an inline ``!`` helper may carry a secret in its text."""
    if helper.startswith("!"):
        return "(inline script)"
    words = helper.split()
    return Path(words[0]).name if words else helper


def proxy(config: Config, env: Mapping[str, str]) -> str:
    """The HTTPS proxy git uses for the central host, without any user info."""
    url = config.remote.url
    if scheme(url) != "https":
        return "none"
    found = _urlmatch(config, env, "http.proxy", url)
    if not found:
        found = next((env[name] for name in _PROXY_VARIABLES if env.get(name)), "")
    return gitops.redact_url(found) if found else "none"


def reach(config: Config, env: Mapping[str, str]) -> str:
    """``ok`` when ``git ls-remote`` reaches the central default branch, else why not."""
    url = config.remote.url
    pattern = f"refs/heads/{config.remote.default_branch}"
    try:
        result = gitops.run_git(
            config,
            ["ls-remote", "--heads", "--", url, pattern],
            env=env,
            check=False,
            timeout=config.git.probe_timeout_seconds,
        )
    except GitError as exc:
        return f"failed ({redact(str(exc))})"
    if result.returncode == 0:
        return "ok"
    reason = redact(gitops.redact_url(gitops.failure_reason(result.stderr)))
    hint = gitops.auth_hint(
        result.stderr,
        url,
        token_env=config.gitlab.token_env,
        token_auth=bool(gitops.token_auth_config(config, env)),
    )
    return f"failed ({reason})" + (f"; {hint}" if hint else "")


def transport_line(config: Config, env: Mapping[str, str]) -> str:
    """The ``transport`` line of ``steersync doctor``."""
    url = config.remote.url
    if not url:
        return "no remote.url configured"
    git_env = gitops.git_environment(env)
    host = gitops.remote_host(url)
    where = f"{scheme(url)} {host}" if host else "local path"
    return (
        f"{where}, credential: {credential_source(config, git_env)}, "
        f"proxy: {proxy(config, git_env)}, reach: {reach(config, git_env)}"
    )


def _urlmatch(config: Config, env: Mapping[str, str], key: str, url: str) -> str:
    result = gitops.run_git(config, ["config", "--get-urlmatch", key, url], env=env, check=False)
    return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
