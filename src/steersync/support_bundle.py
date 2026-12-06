"""``steersync doctor --bundle``: one zip with what a support request needs.

The bundle holds the effective configuration, versions, the doctor output, the Kiro and
fleet checks and a note on logs, plus a README with a correlation id to quote. Every entry
passes through :func:`steersync.logging_utils.redact` before it is written, and remote URLs
through :func:`steersync.gitops.redact_url`; environment variables appear by name only
unless they are known to hold no secret.
"""

import json
import platform
import sys
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from steersync import __version__, gitops
from steersync.config import Config
from steersync.errors import SteersyncError
from steersync.logging_utils import redact

# Variables whose values are shown (redacted); every other listed variable is "set".
_SHOWN_PREFIXES: tuple[str, ...] = ("STEERSYNC_", "KIRO_", "XDG_")
_LISTED_PREFIXES: tuple[str, ...] = (*_SHOWN_PREFIXES, "GITLAB_", "GIT_")
_SECRET_WORDS: tuple[str, ...] = ("TOKEN", "SECRET", "PASSWORD", "PASS", "KEY", "AUTH", "CRED")
LOG_NOTE = (
    "steersync writes its log to stderr only; it keeps no log file.\n"
    "To include a log, rerun the failing command with --log-level DEBUG and attach the "
    "output:\n  steersync --log-level DEBUG <command> 2> steersync-debug.log\n"
)


def default_path(now: datetime | None = None) -> Path:
    """``./steersync-support-<UTC stamp>.zip``."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return Path.cwd() / f"steersync-support-{stamp}.zip"


def config_text(config: Config) -> str:
    """The effective configuration as ``steersync config show`` prints it."""
    data = config.model_dump(mode="json")
    data["remote"]["url"] = gitops.redact_url(data["remote"]["url"])
    return json.dumps(data, indent=2)


def versions(config: Config, kiro: Mapping[str, Any]) -> dict[str, Any]:
    """steersync, Python, git, platform and kiro-cli (from ``kiro-cli --version`` only)."""
    try:
        git = gitops.git_version(config)
    except SteersyncError as exc:
        git = f"unavailable: {exc}"
    return {
        "steersync": __version__,
        "python": sys.version.split()[0],
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "git": git,
        "kiro_cli": kiro.get("cli_version"),
    }


def environment(env: Mapping[str, str], token_env: str) -> str:
    """The steersync related variables; values only where they cannot be secrets."""
    lines: list[str] = []
    for name in sorted(env):
        if name != token_env and not name.startswith(_LISTED_PREFIXES):
            continue
        secret = name == token_env or any(word in name.upper() for word in _SECRET_WORDS)
        if secret or not name.startswith(_SHOWN_PREFIXES):
            lines.append(f"{name}=<set>" if env[name] else f"{name}=<empty>")
        else:
            lines.append(f"{name}={gitops.redact_url(env[name])}")
    return "\n".join(lines) + "\n" if lines else "(none)\n"


def tail(path: Path, lines: int = 200) -> str:
    """The last ``lines`` lines of a text file."""
    text = path.read_text("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:]) + "\n"


def readme(correlation_id: str, created: datetime, names: Sequence[str]) -> str:
    listing = "\n".join(f"  {name}" for name in names)
    return (
        "steersync support bundle\n\n"
        f"correlation id: {correlation_id}\n"
        f"created:        {created.isoformat(timespec='seconds')}\n"
        f"steersync:      {__version__}\n\n"
        "Quote the correlation id when you report the problem. Secrets are redacted\n"
        "(tokens, URL credentials, authorization headers); review the files before\n"
        "sharing them all the same.\n\n"
        f"Files:\n{listing}\n"
    )


def build(
    config: Config,
    env: Mapping[str, str],
    *,
    doctor_text: str,
    kiro: Mapping[str, Any],
    fleet_checks: Sequence[Mapping[str, Any]],
    log_file: Path | None = None,
    correlation_id: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """The correlation id and the bundle entries (name to redacted text)."""
    ident = correlation_id or str(uuid.uuid4())
    created = now or datetime.now(UTC)
    entries: dict[str, str] = {
        "config.json": config_text(config) + "\n",
        "versions.json": json.dumps(versions(config, kiro), indent=2) + "\n",
        "environment.txt": environment(env, config.gitlab.token_env),
        "doctor.txt": doctor_text,
        "doctor-kiro.json": json.dumps(dict(kiro), indent=2, default=str) + "\n",
        "fleet-doctor.json": json.dumps(list(fleet_checks), indent=2, default=str) + "\n",
    }
    if log_file is not None and log_file.is_file():
        entries["steersync.log"] = tail(log_file)
    else:
        entries["log.txt"] = LOG_NOTE
    names = ["README.txt", *entries]
    entries = {"README.txt": readme(ident, created, names), **entries}
    return ident, {name: redact(text) for name, text in entries.items()}


def write(path: Path, entries: Mapping[str, str]) -> Path:
    """Write ``entries`` into the zip at ``path`` (replaced when it exists)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in entries.items():
            archive.writestr(name, text)
    tmp.replace(path)
    return path
