"""The transport line of steersync doctor: scheme, credential source, proxy and reach."""

from pathlib import Path

import pytest

from steersync import transport
from steersync.config import Config, load_config


def _config(tmp_path: Path, env: dict[str, str], url: str, *, token_auth: bool = False) -> Config:
    path = tmp_path / "transport.yaml"
    path.write_text(
        f"remote:\n  url: {url}\ngit:\n  https_token_auth: {str(token_auth).lower()}\n",
        encoding="utf-8",
    )
    return load_config(env=env, explicit=path)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://gitlab.example.com/acme/central.git", "https"),
        ("ssh://git@gitlab.example.com/acme/central.git", "ssh"),
        ("git@gitlab.example.com:acme/central.git", "ssh"),
        ("/srv/git/central.git", "local"),
        ("file:///srv/git/central.git", "local"),
    ],
)
def test_scheme(url: str, expected: str) -> None:
    assert transport.scheme(url) == expected


def test_https_credential_sources(tmp_path: Path, env: dict[str, str]) -> None:
    url = "https://gitlab.example.com/acme/central.git"
    plain = _config(tmp_path, env, url)
    assert transport.credential_source(plain, env) == "none (no git helper)"
    gitconfig = Path(env["GIT_CONFIG_GLOBAL"])
    gitconfig.write_text(
        gitconfig.read_text(encoding="utf-8") + "[credential]\n\thelper = /usr/bin/store --x\n",
        encoding="utf-8",
    )
    assert transport.credential_source(plain, env) == "credential helper store"
    gitconfig.write_text(
        "[credential]\n\thelper = !f() { echo password=x; }; f\n", encoding="utf-8"
    )
    assert transport.credential_source(plain, env) == "credential helper (inline script)"
    token = _config(tmp_path, env, url, token_auth=True)
    assert transport.credential_source(token, env) == "none ($GITLAB_TOKEN is not set)"
    with_token = {**env, "GITLAB_TOKEN": "glpat-test-only"}
    assert transport.credential_source(token, with_token) == "token from $GITLAB_TOKEN"


def test_ssh_credential_source(tmp_path: Path, env: dict[str, str]) -> None:
    config = _config(tmp_path, env, "git@gitlab.example.com:acme/central.git")
    assert transport.credential_source(config, env) == "no ssh-agent (key files only)"
    socket = tmp_path / "agent.sock"
    socket.write_text("", encoding="utf-8")
    assert transport.credential_source(config, {**env, "SSH_AUTH_SOCK": str(socket)}) == (
        "ssh-agent"
    )
    assert transport.proxy(config, {**env, "HTTPS_PROXY": "http://proxy:3128"}) == "none"


def test_proxy_from_git_or_the_environment(tmp_path: Path, env: dict[str, str]) -> None:
    config = _config(tmp_path, env, "https://gitlab.example.com/acme/central.git")
    assert transport.proxy(config, env) == "none"
    proxied = {**env, "HTTPS_PROXY": "http://jdoe:secret@proxy.corp.example.com:3128"}
    assert transport.proxy(config, proxied) == "http://***@proxy.corp.example.com:3128"
    gitconfig = Path(env["GIT_CONFIG_GLOBAL"])
    gitconfig.write_text("[http]\n\tproxy = http://proxy.corp.example.com:8080\n", encoding="utf-8")
    assert transport.proxy(config, proxied) == "http://proxy.corp.example.com:8080"


def test_transport_line_without_a_remote(tmp_path: Path, env: dict[str, str]) -> None:
    path = tmp_path / "empty.yaml"
    path.write_text("remote:\n  url: ''\n", encoding="utf-8")
    config = load_config(env=env, explicit=path)
    assert transport.transport_line(config, env) == "no remote.url configured"


def test_reach_explains_a_refused_ssh_key(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from typing import Any

    from steersync import gitops

    config = _config(tmp_path, env, "git@gitlab.example.com:acme/central.git")

    def fake_execute(command: Any, **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(command), 128, "", "git@gitlab.example.com: Permission denied (publickey).\n"
        )

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    found = transport.reach(config, env)
    assert found.startswith("failed (git@gitlab.example.com: Permission denied (publickey).)")
    assert "https://gitlab.example.com/acme/central.git" in found


def test_reach_reports_a_timeout(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from typing import Any

    from steersync import gitops

    config = _config(tmp_path, env, "https://gitlab.example.com/acme/central.git")

    def fake_execute(command: Any, *, timeout: float, **_: Any) -> Any:
        raise subprocess.TimeoutExpired(list(command), timeout)

    monkeypatch.setattr(gitops, "_execute", fake_execute)
    assert transport.reach(config, env) == "failed (git ls-remote timed out after 15s)"
