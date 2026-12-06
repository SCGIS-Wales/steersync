"""``steersync new``: write a new Kiro file that passes ``steersync lint`` as it stands."""

import os
import sys
from collections.abc import Sequence
from pathlib import Path

import click

from steersync.cli_common import _bootstrap, _fail
from steersync.config import Config
from steersync.errors import SteersyncError
from steersync.interaction import resolve_interaction
from steersync.kiro_rules import HOOK_TRIGGERS
from steersync.paths import ensure_within, global_collection_dir, workspace_collection_dir
from steersync.scaffold import (
    COLLECTION,
    DEFAULT_HOOK_TRIGGER,
    DEFAULT_INCLUSION,
    KINDS,
    ScaffoldError,
    ScaffoldOptions,
    default_description,
    scaffold,
)
from steersync.steering import INCLUSION_MODES

INCLUSION_HELP = {
    "always": "always: loaded in every session",
    "fileMatch": "fileMatch: loaded when a matching file is in context",
    "manual": "manual: loaded when you reference it with #name",
    "auto": "auto: loaded when the request matches its description",
}
DEFAULT_PATTERN = "src/**/*"


def _ask_select(message: str, choices: Sequence[tuple[str, str]], default: str) -> str | None:
    import questionary  # noqa: PLC0415 - interface library, loaded on demand

    options = [questionary.Choice(title, value=value) for value, title in choices]
    answer: str | None = questionary.select(message, choices=options, default=default).ask()
    return answer


def _ask_text(message: str, default: str) -> str | None:
    import questionary  # noqa: PLC0415 - interface library, loaded on demand

    answer: str | None = questionary.text(message, default=default).ask()
    return answer


def _cancelled() -> None:
    click.echo("cancelled", err=True)
    sys.exit(1)


def _steering_options(
    name: str,
    inclusion: str | None,
    patterns: tuple[str, ...],
    description: str | None,
    *,
    interactive: bool,
) -> ScaffoldOptions:
    """Fill in what the flags left out: ask on a terminal, else use the defaults."""
    if inclusion is None:
        if interactive:
            choices = [(mode, INCLUSION_HELP[mode]) for mode in INCLUSION_MODES]
            inclusion = _ask_select("When should Kiro load it?", choices, DEFAULT_INCLUSION)
            if inclusion is None:
                _cancelled()
        else:
            inclusion = DEFAULT_INCLUSION
    assert inclusion is not None  # noqa: S101 - _cancelled exits
    if inclusion == "fileMatch" and not patterns and interactive:
        answer = _ask_text("Files it applies to (glob, comma for several):", DEFAULT_PATTERN)
        if answer is None:
            _cancelled()
        patterns = tuple(p.strip() for p in (answer or "").split(",") if p.strip())
    if inclusion == "auto" and description is None and interactive:
        description = _ask_text(
            "Description (what it covers, then 'Use when ...'):",
            default_description("steering", name),
        )
        if description is None:
            _cancelled()
    return ScaffoldOptions(inclusion, patterns, description or None)


def _target_dir(config: Config, kind: str, root: Path | None, *, use_global: bool) -> Path:
    name = COLLECTION[kind]
    collection = config.enabled_collections().get(name)
    if collection is None:
        raise ScaffoldError(f"the {name} collection is disabled in configuration")
    if use_global:
        directory = global_collection_dir(collection, os.environ)
        if directory is None:
            raise ScaffoldError(f"the {name} collection has no global directory")
        return directory
    if root is None:
        raise ScaffoldError("not inside a git repository; run it in one, or use --global")
    directory = workspace_collection_dir(collection, root)
    if directory is None:
        raise ScaffoldError(f"the {name} collection has no workspace directory")
    return directory


def _display(path: Path) -> str:
    try:
        return path.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(path)


@click.command("new")
@click.argument("kind", type=click.Choice(KINDS))
@click.argument("name")
@click.option(
    "--global", "use_global", is_flag=True, help="Write under ~/.kiro instead of this workspace."
)
@click.option(
    "--inclusion",
    type=click.Choice(INCLUSION_MODES),
    help="Steering only: when Kiro loads it (asked on a terminal; default manual).",
)
@click.option(
    "--pattern",
    "patterns",
    multiple=True,
    help="Steering with fileMatch: a glob of the files it applies to. Repeat for several.",
)
@click.option("--description", help="What it covers and when to use it.")
@click.option(
    "--trigger",
    type=click.Choice(sorted(HOOK_TRIGGERS)),
    default=DEFAULT_HOOK_TRIGGER,
    show_default=True,
    help="Hook only: the event that runs it.",
)
@click.option("--force", is_flag=True, help="Replace a file that already exists.")
@click.option("--no-input", is_flag=True, help="Never prompt.")
@click.pass_context
def new(
    ctx: click.Context,
    kind: str,
    name: str,
    use_global: bool,
    inclusion: str | None,
    patterns: tuple[str, ...],
    description: str | None,
    trigger: str,
    force: bool,
    no_input: bool,
) -> None:
    """Create a steering file, skill, agent, hook or prompt that passes lint.

    Writes to .kiro/ in this repository, or to ~/.kiro with --global. Never replaces an
    existing file unless --force.
    """
    config, root = _bootstrap(ctx)
    interaction = resolve_interaction(
        yes=False, no_input=no_input, force=force, dry_run=False, output="text"
    )
    try:
        if kind == "steering":
            options = _steering_options(
                name, inclusion, patterns, description, interactive=interaction.interactive
            )
        else:
            options = ScaffoldOptions(description=description, trigger=trigger)
        files = scaffold(kind, name, options)
        directory = _target_dir(config, kind, root, use_global=use_global)
        targets = [(ensure_within(directory, Path(f.relative)), f.content) for f in files]
    except SteersyncError as exc:
        _fail(exc)
        raise AssertionError from exc  # pragma: no cover - _fail always exits
    existing = [path for path, _ in targets if path.exists()]
    if existing and not force:
        for path in existing:
            click.echo(f"{_display(path)} already exists; use --force to replace it", err=True)
        sys.exit(2)
    for path, content in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        click.echo(f"wrote {_display(path)}")
    click.echo("Next: edit it, then steersync lint")
