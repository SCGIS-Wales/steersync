"""``steersync completion``: shell completion scripts, and the dynamic value completers.

The script comes from click's own shell completion (``_STEERSYNC_COMPLETE``), generated in
process. ``--install`` writes it to the directory each shell loads completions from, so no
``eval`` runs when a shell starts. The completers read local files only (configuration and
the backup directory): they never use the network and never raise.
"""

import logging
import os
from collections.abc import Mapping
from pathlib import Path

import click
from click.shell_completion import CompletionItem, get_completion_class

from steersync import backups, gitops
from steersync.config import load_config
from steersync.paths import backup_root

log = logging.getLogger(__name__)

PROG_NAME = "steersync"
COMPLETE_VAR = "_STEERSYNC_COMPLETE"
SHELLS: tuple[str, ...] = ("bash", "zsh", "fish")
ZSH_SETUP = (
    "add these lines to ~/.zshrc (before any other compinit call), then open a new shell:\n"
    "  fpath=(~/.zfunc $fpath)\n"
    "  autoload -Uz compinit && compinit"
)


def script(command: click.Command, shell: str) -> str:
    """The completion script of ``command`` for ``shell``."""
    cls = get_completion_class(shell)
    if cls is None:  # pragma: no cover - SHELLS only lists shells click knows
        msg = f"unsupported shell: {shell}"
        raise click.BadParameter(msg)
    source = cls(command, {}, PROG_NAME, COMPLETE_VAR).source()
    return source if source.endswith("\n") else source + "\n"


def install_path(shell: str, env: Mapping[str, str]) -> Path:
    """Where ``shell`` picks up a completion file without any change to its rc file (but zsh)."""
    home = Path(env.get("HOME") or Path.home()).expanduser()
    if shell == "bash":
        data = env.get("XDG_DATA_HOME")
        base = Path(data).expanduser() if data else home / ".local" / "share"
        return base / "bash-completion" / "completions" / PROG_NAME
    if shell == "zsh":
        return home / ".zfunc" / f"_{PROG_NAME}"
    config = env.get("XDG_CONFIG_HOME")
    base = Path(config).expanduser() if config else home / ".config"
    return base / "fish" / "completions" / f"{PROG_NAME}.fish"


@click.command("completion")
@click.argument("shell", type=click.Choice(SHELLS))
@click.option(
    "--install",
    is_flag=True,
    help="Write the script where the shell loads completions from (no eval at shell start).",
)
@click.pass_context
def completion(ctx: click.Context, shell: str, install: bool) -> None:
    """Print the shell completion script for bash, zsh or fish.

    Without --install, load it yourself, e.g. `steersync completion bash > <file>`.
    Collection names (--collection) and backup ids (steersync restore) complete too.
    """
    text = script(ctx.find_root().command, shell)
    if not install:
        click.echo(text, nl=False)
        return
    target = install_path(shell, os.environ)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    click.echo(f"written: {target}")
    if shell == "zsh":
        click.echo(ZSH_SETUP)
    else:
        click.echo("open a new shell to use it")


def _matching(names: list[str], incomplete: str, helps: Mapping[str, str]) -> list[CompletionItem]:
    return [
        CompletionItem(name, help=helps.get(name) or None)
        for name in names
        if name.startswith(incomplete)
    ]


def complete_collections(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list[CompletionItem]:
    """The collection names of the effective configuration (local files only)."""
    del param
    try:
        env = os.environ
        explicit = ctx.find_root().params.get("config_path")
        bootstrap = load_config(env=env, explicit=explicit)
        root = gitops.repo_toplevel(bootstrap, Path.cwd(), env=gitops.git_environment(env))
        config = load_config(workspace_root=root, env=env, explicit=explicit)
        collections = config.enabled_collections()
        helps = {name: c.description for name, c in collections.items()}
        return _matching(list(collections), incomplete, helps)
    except Exception as exc:  # completion must never fail the shell
        log.debug("collection completion failed: %s", exc)
        return []


def complete_backups(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list[CompletionItem]:
    """The backup ids ``steersync restore`` accepts, newest first."""
    del ctx, param
    try:
        found = backups.listing(backup_root(os.environ))
        helps: dict[str, str] = {}
        for backup in found:
            helps.setdefault(backup.stamp, f"{backup.project} ({len(backup.items)} file(s))")
        return _matching(list(helps), incomplete, helps)
    except Exception as exc:  # completion must never fail the shell
        log.debug("backup completion failed: %s", exc)
        return []


def attach_backup_completion(command: click.Command) -> None:
    """Complete the backup id argument of ``command`` (``restore`` and ``fleet restore``)."""
    for param in command.params:
        if isinstance(param, click.Argument) and param.name == "stamp":
            param._custom_shell_complete = complete_backups  # no public setter in click
